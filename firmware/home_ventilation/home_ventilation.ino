/*
 * home_ventilation — fan controller firmware (active sketch)
 *
 * Board: NodeMCU V2 (ESP8266). Pin budget is tight: the fan controller needs
 *        5 digital signals + A0 and the panel 5 more. A_ON and B_ON are tied
 *        to one pin because the firmware always drives them identically,
 *        which makes everything fit into D0–D8 while RX/TX stay free for
 *        USB flashing + serial monitor.
 *
 * Hardware:
 *   - fan controller board (4 fans: 2 on side A, 2 on side B)
 *   - 4-digit 16-segment display (HT16K33 driver, I2C)
 *   - 1x mode button, 1x rotary encoder
 *
 * Modes:
 *   OFF   – all fans off (power-on default)
 *   VENT  – both sides run (one inwards, one outwards); the sides
 *           auto-switch every 90 s
 *   COOL  – both sides run with a fixed orientation; the orientation is
 *           settable from Home Assistant
 *           (A_IN = side A inwards / side B outwards, B_IN = reversed)
 *
 * MQTT (Home Assistant MQTT auto-discovery, base topic "homevent/<floor_id>"):
 *   commands:  <base>/set/mode          OFF | VENT | COOL
 *              <base>/set/level         1..4 (1=60 %, 2=80 %, 3=90 %, 4=100 %)
 *              <base>/set/orientation   A_IN | B_IN
 *              <base>/set/brightness    0..15 (display)
 *   state (retained):
 *              <base>/state/mode        OFF | VENT | COOL
 *              <base>/state/level       1..4
 *              <base>/state/orientation A_IN | B_IN (effective)
 *              <base>/state/voltage     fan supply voltage in V
 *              <base>/state/online      "online" / "offline" (LWT)
 *              <base>/state/fault       ON | OFF
 *              <base>/state/node        JSON identity, IP and OTA endpoint
 *
 * Libraries (Arduino IDE Library Manager):
 *   - "MQTT" (256dpi arduino-mqtt)
 *   - "SparkFun Qwiic Alphanumeric Display Arduino Library" (class HT16K33)
 *
 * S1 credentials live in LittleFS /config.bin (plaintext; physical access is
 * trusted), with /config.tmp during saves. Serial scrollback and shell history
 * can expose typed credentials. FACTORY_RESET is a logical wipe, not a secure
 * flash erase; use a full-chip erase via USB before disposal.
 *
 * Serial test commands (57600 baud, one per line, e.g. in arduino-cli monitor):
 *   OFF | VENT | COOL            switch mode
 *   A_IN | A_OUT | B_IN | B_OUT  set airflow orientation
 *   LEVEL <1-4>                  set fan level
 *   STATUS                       dump mode/level/orientation/voltage/pins
 *   HELP                         list commands
 * The fan level is set with the rotary encoder (or LEVEL command); the display
 * shows the mode for 1 s, then the level as a bar scale (right two vertical
 * segments per digit, growing from the right). The display blanks after 30 s
 * without local button/rotary input, when the main loop next runs; blocking
 * work (including OTA transfers) can postpone display servicing and blanking.
 * Input edges (button/rotary) that occur
 * while the main loop is blocked are not latched and are lost. The first input
 * while blank only wakes it (showing the current OFF text or level bar) and is
 * consumed. Rotary input is ignored for 500 ms after a rotary-triggered wake so
 * contact bounce cannot change the fan level. MQTT/serial commands and VENT
 * activity neither wake the display nor reset the timer.
 *
 * Push-only OTA:
 *   - ArduinoOTA listens only while provisioned, network-ready and in OFF mode;
 *     the listener is started and stopped dynamically as those conditions change.
 *   - Hostname homevent-<floor_id>, port 8266, password required. A push while
 *     VENT/COOL gets no response and times out; the HA integration defers it.
 *   - A failed UDP listen (port 8266 already bound/resource exhaustion) is
 *     retried every 60 s while all gates remain open.
 *   - Application-only updates preserve LittleFS provisioning. SW_VERSION is
 *     reported in STATUS, discovery and the node topic: CI injects X.Y.Z (release
 *     tag vX.Y.Z must match), while local builds use "dev".
 *
 * Wiring (NodeMCU V2):
 *   fan speed PWM   D5  (GPIO14), 40 kHz
 *   A_ON + B_ON     D8  (GPIO15), tied together; active LOW (inverted):
 *                   LOW = fans on, HIGH = fans off
 *   side A dir      D3  (GPIO0)   0 = inwards fan, 1 = outwards fan
 *                   (boot strapping: must read HIGH at reset — the legacy
 *                    sketch used this pin as direction output successfully)
 *   side B dir      D0  (GPIO16)  plain digital output (no PWM/pull-up needed)
 *   voltage read    A0  12 V supply divided down to max 3.3 V at the pin
 *   display I2C     D2/GPIO4 (SDA), D1/GPIO5 (SCL)
 *   mode button     D4  (GPIO2, INPUT_PULLUP, LOW = pressed)
 *   rotary encoder  D6/GPIO12, D7/GPIO13 (INPUT_PULLUP)
 *   GND             common ground with the 12 V system
 */

#include <ESP8266WiFi.h>
#include <MQTT.h>
#include <Wire.h>
#include <ArduinoOTA.h>
#include <SparkFun_Alphanumeric_Display.h>
#include <LittleFS.h>

// Reported by STATUS, discovery and the node topic. CI injects X.Y.Z; release
// tag vX.Y.Z must match. Local builds fall back to "dev".
#ifndef SW_VERSION
#define SW_VERSION "dev"
#endif

#define CONFIG_PATH "/config.bin"
#define CONFIG_TMP_PATH "/config.tmp"
#define CONFIG_MAGIC "HVNT"
#define CONFIG_RECORD_SIZE 1024
#define CONFIG_SCHEMA_VERSION 1
#define SERIAL_LINE_BYTES 1152
#define OTA_PORT 8266
// begin() has no status return. Retry a failed UDP listen once per minute while
// OTA is gated on; core begin() is a no-op once initialized.
#define OTABEGIN_RETRY_MS 60000UL
#define WIFI_ATTEMPT_TIMEOUT_MS 15000UL
#define MQTT_TIMEOUT_MS 1000
#define MQTT_READ_BUFFER_SIZE 128
#define MQTT_WRITE_BUFFER_SIZE 512
#define BACKOFF_INITIAL_MS 1000UL
#define BACKOFF_CEILING_MS 30000UL
// Human-scale pauses during manual provisioning are normal. 30 s still discards
// stale partial commands left across very long main-loop blocks (network stalls);
// late suffixes are still discarded through the next newline. The first-byte guard
// (timeout starts only once a line has bytes) and the pre-byte expiration checks
// from fix round 1 remain unchanged.
#define SERIAL_INTER_BYTE_TIMEOUT_MS 30000UL
#define SERIAL_READ_BUDGET 64

#define CFG_WIFI_SSID_OFFSET 16
#define CFG_WIFI_PASS_OFFSET 49
#define CFG_MQTT_HOST_OFFSET 114
#define CFG_MQTT_PORT_OFFSET 368
#define CFG_MQTT_USER_OFFSET 370
#define CFG_MQTT_PASS_OFFSET 499
#define CFG_OTA_PASS_OFFSET 628
#define CFG_FLOOR_ID_OFFSET 693
#define CFG_FLOOR_NAME_OFFSET 726
#define CFG_RESERVED_OFFSET 791
#define CFG_CRC_OFFSET 1020
#define CFG_WIFI_SSID_SIZE 33
#define CFG_WIFI_PASS_SIZE 65
#define CFG_MQTT_HOST_SIZE 254
#define CFG_MQTT_USER_SIZE 129
#define CFG_MQTT_PASS_SIZE 129
#define CFG_OTA_PASS_SIZE 65
#define CFG_FLOOR_ID_SIZE 33
#define CFG_FLOOR_NAME_SIZE 65
#define CFG_RESERVED_SIZE 229

// ============ PIN MAP (NodeMCU V2 / ESP8266) ============

#define PIN_PWM       14   // D5
#define PIN_ON        15   // D8  — A_ON and B_ON tied together, active LOW
#define PIN_A_DIR      0   // D3
#define PIN_B_DIR     16   // D0
#define PIN_V_FB      A0
#define PIN_SDA        4   // D2
#define PIN_SCL        5   // D1
#define PIN_BUTTON     2   // D4
#define PIN_ROTARY_1  12   // D6
#define PIN_ROTARY_2  13   // D7

// ============ TUNING ============

#define FAN_PWM_FREQ_HZ  40000
// Duty (of 255) that means 100 % speed. The legacy example scaled 100 % to
// 80/255 on this controller; adjust if yours differs (e.g. 255).
#define FAN_PWM_FULL 80

#define VENT_SWITCH_MS     90000u   // side switch interval in VENT mode
#define ORIENT_GAP_MS      100u     // power-off gap while switching direction
#define VOLTAGE_PERIOD_MS  2000u    // voltage readback + publish interval
#define FAULT_VOLTAGE      8.0f     // fault if fans run below this (12 V system)
// Volts per ADC count. ESP8266 ADC is 10-bit (0..1023) and the NodeMCU A0 pin
// accepts 0..3.3 V, so 12 V must be divided to 3.3 V. Calibrate at bring-up:
// 12.0f / <adc reading at 12 V>.
#define VOLTAGE_PER_COUNT  (12.0f / 1023.0f)

#define DEBOUNCE 200
#define DISPLAY_TIMEOUT_MS 30000UL
#define ROTARY_WAKE_GUARD_MS 500UL

// ============ TYPES & STATE ============

enum class Mode : uint8_t { OFF = 0, VENT = 1, COOL = 2 };
enum class Orient : uint8_t { A_IN = 0, B_IN = 1 };
enum class ConfigStatus : uint8_t { MISSING, PARTIAL, COMPLETE, CORRUPT, MOUNT_ERROR };
enum class NetworkStatus : uint8_t {
  DISABLED, WIFI_CONNECTING, WIFI_BACKOFF, MQTT_BACKOFF, MQTT_ATTEMPT, READY
};
enum class ConfigGroup : uint8_t { WIFI = 0, MQTT = 1, OTA = 2, FLOOR = 3 };
struct SerialToken {
  char* text;
  bool quoted;
};

static ConfigStatus configStatus = ConfigStatus::MISSING;
static NetworkStatus networkStatus = NetworkStatus::DISABLED;
static bool pendingReboot = false;
static uint8_t committedRecord[CONFIG_RECORD_SIZE];
static uint8_t candidateRecord[CONFIG_RECORD_SIZE];
static uint8_t readBackChunk[64];
static char serialLine[SERIAL_LINE_BYTES];
static size_t serialLineLength = 0;
static bool serialDiscard = false;
static bool serialTimeoutDiscard = false;
static unsigned long serialLastByteTime = 0;
static unsigned long networkStateSince = 0;
static unsigned long backoffMs = BACKOFF_INITIAL_MS;

// User-facing fan levels: level (index 1..4) -> internal percent.
// The real percent is never exposed to HA or the display, only the level.
static const int LEVEL_PERCENT[5] = { 0, 60, 80, 90, 100 };

// Display
HT16K33 display;
bool displayConnected = false;
bool displayAwake = true;
unsigned long lastUserActivity = 0;

// Button
int buttonStateLast;
unsigned long buttonLastPressed;

// Rotary
#define CW 1
#define CCW -1
#define STATIC 0
int rotaryStateLast1;
unsigned long rotaryGuardStart = 0;
bool rotaryGuardActive = false;

// Fan state
Mode mode = Mode::OFF;
Orient orientation = Orient::A_IN;
int targetLevel = 1;      // user level 1..4 (rotary / HA / serial)
int targetSpeed = LEVEL_PERCENT[1];  // internal percent, derived from targetLevel
int currentSpeed = 0;     // 0..100, ramped towards targetSpeed
unsigned long lastStepTime = 0;
unsigned long lastSwitchTime = 0;   // VENT oscillation timer
bool showDutyCycle = false;
unsigned long lastModeChangeTime = 0;

// Telemetry
bool fault = false;
float lastVoltage = 0.0f;
unsigned long lastVoltageTime = 0;

// MQTT
class MqttQueue {
  private:
    static const int QUEUE_SIZE = 10;

    struct QueueItem {
      String topic;
      String message;
    };

    QueueItem items[QUEUE_SIZE];

    int head = 0;
    int tail = 0;
    int count = 0;

  public:
    bool push(String topic, String message) {
      if (isFull()) {
        return false;
      }

      items[tail].topic = topic;
      items[tail].message = message;

      tail = (tail + 1) % QUEUE_SIZE;
      count++;

      return true;
    }

    bool pop(String &topic, String &message) {
      if (isEmpty()) {
        return false;
      }

      topic = items[head].topic;
      message = items[head].message;

      head = (head + 1) % QUEUE_SIZE;
      count--;

      return true;
    }

    bool isEmpty() {
      return count == 0;
    }

    bool isFull() {
      return count == QUEUE_SIZE;
    }
};

WiFiClient net;
// Worst accepted MQTT 3.1.1 CONNECT: 10-byte variable header + clientId
// (41-char objId + '-' + 17-char MAC + 2) + LWT (41-char baseTopic +
// 13-char "/state/online" + 2 + 7-char "offline" + 2) + username/password
// (128 + 2 each) = 396 bytes remaining length. With a 1-byte packet type and
// 2-byte remaining-length field, the total is 399 bytes; 512 leaves 113 bytes
// of margin. The 128-byte read buffer remains sufficient for small ACKs and
// incoming set/# commands. The larger write buffer adds 384 bytes of heap.
MQTTClient client(MQTT_READ_BUFFER_SIZE, MQTT_WRITE_BUFFER_SIZE);
MqttQueue mqttReceived;

String baseTopic;
String objId;
String clientId;
String otaHostname;
String runtimeFloorId;
String runtimeFloorName;
uint32_t lastNodeIp = 0;

String TOPIC_SET_MODE;
String TOPIC_SET_LEVEL;
String TOPIC_SET_ORIENT;
String TOPIC_SET_BRIGHT;
String TOPIC_STATE_MODE;
String TOPIC_STATE_LEVEL;
String TOPIC_STATE_ORIENT;
String TOPIC_STATE_VOLT;
String TOPIC_STATE_ONLINE;
String TOPIC_STATE_FAULT;
String TOPIC_STATE_NODE;
String SUB_TOPIC;

void forceFansOff();
void stopNetworkServices();
void publishDiscovery();

// ============ RUNTIME CONFIGURATION ============

bool configActive() {
  return configStatus == ConfigStatus::COMPLETE && !pendingReboot;
}

const char* configStatusStr() {
  switch (configStatus) {
    case ConfigStatus::MISSING: return "MISSING";
    case ConfigStatus::PARTIAL: return "PARTIAL";
    case ConfigStatus::COMPLETE: return "COMPLETE";
    case ConfigStatus::CORRUPT: return "CORRUPT";
    default: return "MOUNT_ERROR";
  }
}

const char* networkStatusStr() {
  switch (networkStatus) {
    case NetworkStatus::DISABLED: return "DISABLED";
    case NetworkStatus::WIFI_CONNECTING: return "WIFI_CONNECTING";
    case NetworkStatus::WIFI_BACKOFF: return "WIFI_BACKOFF";
    case NetworkStatus::MQTT_BACKOFF: return "MQTT_BACKOFF";
    case NetworkStatus::MQTT_ATTEMPT: return "MQTT_ATTEMPT";
    default: return "READY";
  }
}

uint8_t configGroupBit(ConfigGroup group) {
  return (uint8_t)(1U << (uint8_t)group);
}

bool recordHasGroup(const uint8_t* record, ConfigGroup group) {
  return (read32LE(record + 8) & configGroupBit(group)) != 0;
}

const char* configGroupName(ConfigGroup group) {
  switch (group) {
    case ConfigGroup::WIFI: return "WIFI";
    case ConfigGroup::MQTT: return "MQTT";
    case ConfigGroup::OTA: return "OTA";
    default: return "FLOOR";
  }
}

const char* recordString(uint16_t offset) {
  return reinterpret_cast<const char*>(committedRecord + offset);
}

uint16_t read16LE(const uint8_t* p) {
  return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}

uint32_t read32LE(const uint8_t* p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
    ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

void write16LE(uint8_t* p, uint16_t value) {
  p[0] = (uint8_t)value;
  p[1] = (uint8_t)(value >> 8);
}

void write32LE(uint8_t* p, uint32_t value) {
  p[0] = (uint8_t)value;
  p[1] = (uint8_t)(value >> 8);
  p[2] = (uint8_t)(value >> 16);
  p[3] = (uint8_t)(value >> 24);
}

uint32_t crc32Update(uint32_t crc, const uint8_t* data, size_t length) {
  for (size_t i = 0; i < length; i++) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; bit++) {
      crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0UL);
    }
  }
  return crc;
}

uint32_t crc32Compute(const uint8_t* data, size_t length) {
  return crc32Update(0xFFFFFFFFUL, data, length) ^ 0xFFFFFFFFUL;
}

bool slotLength(const uint8_t* record, uint16_t offset, uint16_t capacity,
  size_t& length) {
  size_t i = 0;
  while (i < capacity && record[offset + i] != 0) i++;
  if (i == capacity) return false;
  length = i;
  for (size_t j = i + 1; j < capacity; j++) {
    if (record[offset + j] != 0) return false;
  }
  return true;
}

bool slotZero(const uint8_t* record, uint16_t offset, uint16_t capacity) {
  for (uint16_t i = 0; i < capacity; i++) {
    if (record[offset + i] != 0) return false;
  }
  return true;
}

bool validNoControls(const uint8_t* value, size_t length) {
  for (size_t i = 0; i < length; i++) {
    if (value[i] < 0x20 || value[i] == 0x7F) return false;
  }
  return true;
}

bool validSsidValue(const uint8_t* value, size_t length) {
  return length >= 1 && length <= 32 && validNoControls(value, length);
}

bool validWifiPassValue(const uint8_t* value, size_t length) {
  return (length == 0 || (length >= 8 && length <= 64)) &&
    validNoControls(value, length);
}

// IPv4-only build: accept hostnames/IPv4 literals, but no IPv6 colons or ports.
bool validHostValue(const uint8_t* value, size_t length) {
  if (length < 1 || length > 253) return false;
  for (size_t i = 0; i < length; i++) {
    uint8_t c = value[i];
    bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
      (c >= '0' && c <= '9') || c == '.' || c == '-' || c == '_';
    if (!ok) return false;
  }
  return true;
}

bool validUserValue(const uint8_t* value, size_t length) {
  (void)value;
  return length <= 128;
}

bool validOtaPassValue(const uint8_t* value, size_t length) {
  (void)value;
  return length >= 1 && length <= 64;
}

bool validFloorIdValue(const uint8_t* value, size_t length) {
  if (length < 1 || length > 32) return false;
  bool previousHyphen = true;
  for (size_t i = 0; i < length; i++) {
    uint8_t c = value[i];
    bool alphaNumeric = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9');
    if (alphaNumeric) {
      previousHyphen = false;
    } else if (c == '-') {
      if (previousHyphen || i + 1 == length) return false;
      previousHyphen = true;
    } else {
      return false;
    }
  }
  return !previousHyphen;
}

bool validFloorNameValue(const uint8_t* value, size_t length) {
  if (length < 1 || length > 64) return false;
  size_t i = 0;
  while (i < length) {
    uint8_t c = value[i++];
    uint32_t codepoint = c;
    uint8_t extra = 0;
    if (c >= 0xC2 && c <= 0xDF) {
      extra = 1;
      codepoint = c & 0x1F;
    } else if (c >= 0xE0 && c <= 0xEF) {
      extra = 2;
      codepoint = c & 0x0F;
    } else if (c >= 0xF0 && c <= 0xF4) {
      extra = 3;
      codepoint = c & 0x07;
    } else if (c >= 0x80) {
      return false;
    }
    if (i + extra > length) return false;
    for (uint8_t j = 0; j < extra; j++) {
      uint8_t next = value[i++];
      if ((next & 0xC0) != 0x80) return false;
      codepoint = (codepoint << 6) | (next & 0x3F);
    }
    if (extra == 2 && c == 0xE0 && value[i - 2] < 0xA0) return false;
    if (extra == 2 && c == 0xED && value[i - 2] >= 0xA0) return false;
    if (extra == 3 && c == 0xF0 && value[i - 3] < 0x90) return false;
    if (extra == 3 && c == 0xF4 && value[i - 3] > 0x8F) return false;
    if (codepoint > 0x10FFFF || (codepoint >= 0xD800 && codepoint <= 0xDFFF)) {
      return false;
    }
    if (codepoint <= 0x1F || (codepoint >= 0x7F && codepoint <= 0x9F)) {
      return false;
    }
  }
  return true;
}

bool validRecordFields(const uint8_t* record) {
  size_t ssidLength, wifiPassLength, hostLength, userLength, mqttPassLength;
  size_t otaPassLength, floorIdLength, floorNameLength;
  if (!slotLength(record, CFG_WIFI_SSID_OFFSET, CFG_WIFI_SSID_SIZE, ssidLength) ||
      !slotLength(record, CFG_WIFI_PASS_OFFSET, CFG_WIFI_PASS_SIZE, wifiPassLength) ||
      !slotLength(record, CFG_MQTT_HOST_OFFSET, CFG_MQTT_HOST_SIZE, hostLength) ||
      !slotLength(record, CFG_MQTT_USER_OFFSET, CFG_MQTT_USER_SIZE, userLength) ||
      !slotLength(record, CFG_MQTT_PASS_OFFSET, CFG_MQTT_PASS_SIZE, mqttPassLength) ||
      !slotLength(record, CFG_OTA_PASS_OFFSET, CFG_OTA_PASS_SIZE, otaPassLength) ||
      !slotLength(record, CFG_FLOOR_ID_OFFSET, CFG_FLOOR_ID_SIZE, floorIdLength) ||
      !slotLength(record, CFG_FLOOR_NAME_OFFSET, CFG_FLOOR_NAME_SIZE, floorNameLength)) {
    return false;
  }

  if (recordHasGroup(record, ConfigGroup::WIFI)) {
    if (!validSsidValue(record + CFG_WIFI_SSID_OFFSET, ssidLength) ||
        !validWifiPassValue(record + CFG_WIFI_PASS_OFFSET, wifiPassLength)) return false;
  } else if (!slotZero(record, CFG_WIFI_SSID_OFFSET, CFG_WIFI_SSID_SIZE) ||
      !slotZero(record, CFG_WIFI_PASS_OFFSET, CFG_WIFI_PASS_SIZE)) {
    return false;
  }

  if (recordHasGroup(record, ConfigGroup::MQTT)) {
    uint16_t port = read16LE(record + CFG_MQTT_PORT_OFFSET);
    if (!validHostValue(record + CFG_MQTT_HOST_OFFSET, hostLength) || port == 0 ||
        !validUserValue(record + CFG_MQTT_USER_OFFSET, userLength) ||
        !validUserValue(record + CFG_MQTT_PASS_OFFSET, mqttPassLength) ||
        (userLength == 0 && mqttPassLength != 0)) return false;
  } else if (!slotZero(record, CFG_MQTT_HOST_OFFSET, CFG_MQTT_HOST_SIZE) ||
      !slotZero(record, CFG_MQTT_USER_OFFSET, CFG_MQTT_USER_SIZE) ||
      !slotZero(record, CFG_MQTT_PASS_OFFSET, CFG_MQTT_PASS_SIZE) ||
      read16LE(record + CFG_MQTT_PORT_OFFSET) != 0) {
    return false;
  }

  if (recordHasGroup(record, ConfigGroup::OTA)) {
    if (!validOtaPassValue(record + CFG_OTA_PASS_OFFSET, otaPassLength)) return false;
  } else if (!slotZero(record, CFG_OTA_PASS_OFFSET, CFG_OTA_PASS_SIZE)) {
    return false;
  }

  if (recordHasGroup(record, ConfigGroup::FLOOR)) {
    if (!validFloorIdValue(record + CFG_FLOOR_ID_OFFSET, floorIdLength) ||
        !validFloorNameValue(record + CFG_FLOOR_NAME_OFFSET, floorNameLength)) return false;
  } else if (!slotZero(record, CFG_FLOOR_ID_OFFSET, CFG_FLOOR_ID_SIZE) ||
      !slotZero(record, CFG_FLOOR_NAME_OFFSET, CFG_FLOOR_NAME_SIZE)) {
    return false;
  }
  return true;
}

bool validRecord(const uint8_t* record) {
  if (memcmp(record, CONFIG_MAGIC, 4) != 0) return false;
  if (read16LE(record + 4) != CONFIG_SCHEMA_VERSION ||
      read16LE(record + 6) != CONFIG_RECORD_SIZE) return false;
  uint32_t presence = read32LE(record + 8);
  if ((presence & ~0x0FUL) != 0) return false;
  for (uint16_t i = 0; i < CFG_RESERVED_SIZE; i++) {
    if (record[CFG_RESERVED_OFFSET + i] != 0) return false;
  }
  if (crc32Compute(record, CFG_CRC_OFFSET) != read32LE(record + CFG_CRC_OFFSET)) {
    return false;
  }
  return validRecordFields(record);
}

void mountAndLoadConfig() {
  memset(committedRecord, 0, sizeof(committedRecord));
  memset(candidateRecord, 0, sizeof(candidateRecord));
  LittleFSConfig cfg(false);
  if (!LittleFS.setConfig(cfg) || !LittleFS.begin()) {
    configStatus = ConfigStatus::MOUNT_ERROR;
    return;
  }
  LittleFS.remove(CONFIG_TMP_PATH);
  if (!LittleFS.exists(CONFIG_PATH)) {
    configStatus = ConfigStatus::MISSING;
    return;
  }
  File file = LittleFS.open(CONFIG_PATH, "r");
  if (!file || file.size() != CONFIG_RECORD_SIZE) {
    if (file) file.close();
    configStatus = ConfigStatus::CORRUPT;
    return;
  }
  size_t received = file.read(candidateRecord, CONFIG_RECORD_SIZE);
  file.close();
  if (received != CONFIG_RECORD_SIZE || !validRecord(candidateRecord)) {
    memset(candidateRecord, 0, sizeof(candidateRecord));
    configStatus = ConfigStatus::CORRUPT;
    return;
  }
  memcpy(committedRecord, candidateRecord, CONFIG_RECORD_SIZE);
  configStatus = read32LE(committedRecord + 8) == 0x0FUL
    ? ConfigStatus::COMPLETE : ConfigStatus::PARTIAL;
}

bool verifyRecordFile(const char* path, const uint8_t* expected) {
  File file = LittleFS.open(path, "r");
  if (!file || file.size() != CONFIG_RECORD_SIZE) {
    if (file) file.close();
    return false;
  }
  uint32_t crc = 0xFFFFFFFFUL;
  size_t total = 0;
  while (total < CONFIG_RECORD_SIZE) {
    size_t wanted = CONFIG_RECORD_SIZE - total;
    if (wanted > sizeof(readBackChunk)) wanted = sizeof(readBackChunk);
    size_t received = file.read(readBackChunk, wanted);
    if (received != wanted || memcmp(readBackChunk, expected + total, wanted) != 0) {
      file.close();
      return false;
    }
    // The stored CRC covers only bytes 0..1019, not its own four bytes at
    // 1020..1023. Clip the final chunk so those stored bytes are excluded.
    if (total < CFG_CRC_OFFSET) {
      size_t crcLength = wanted;
      if (total + crcLength > CFG_CRC_OFFSET) {
        crcLength = CFG_CRC_OFFSET - total;
      }
      crc = crc32Update(crc, readBackChunk, crcLength);
    }
    total += wanted;
  }
  uint8_t storedCrcBytes[4];
  file.seek(CFG_CRC_OFFSET);
  if (file.read(storedCrcBytes, sizeof(storedCrcBytes)) != sizeof(storedCrcBytes)) {
    file.close();
    return false;
  }
  file.close();
  crc ^= 0xFFFFFFFFUL;
  // The full-file memcmp above and this stored-CRC check must both pass.
  return crc == read32LE(storedCrcBytes);
}

void copyRecordSlot(uint8_t* record, uint16_t offset, uint16_t capacity,
  const char* value) {
  memset(record + offset, 0, capacity);
  size_t length = strlen(value);
  memcpy(record + offset, value, length);
}

bool saveConfigGroup(ConfigGroup group, const char* first, uint16_t port,
  const char* second, const char* third) {
  if (configStatus == ConfigStatus::CORRUPT) {
    Serial.println("ERR factory_reset_required");
    return false;
  }
  if (configStatus == ConfigStatus::MOUNT_ERROR) {
    Serial.println("ERR mount_failed");
    return false;
  }

  size_t firstLength = strlen(first);
  size_t secondLength = second ? strlen(second) : 0;
  size_t thirdLength = third ? strlen(third) : 0;
  const uint8_t* firstBytes = reinterpret_cast<const uint8_t*>(first);
  const uint8_t* secondBytes = reinterpret_cast<const uint8_t*>(second);
  const uint8_t* thirdBytes = reinterpret_cast<const uint8_t*>(third);
  if (group == ConfigGroup::WIFI) {
    if (!validSsidValue(firstBytes, firstLength)) {
      Serial.println("ERR invalid wifi_ssid");
      return false;
    }
    if (!validWifiPassValue(secondBytes, secondLength)) {
      Serial.println("ERR invalid wifi_pass");
      return false;
    }
  } else if (group == ConfigGroup::MQTT) {
    if (!validHostValue(firstBytes, firstLength)) {
      Serial.println("ERR invalid mqtt_host");
      return false;
    }
    if (port == 0) {
      Serial.println("ERR invalid mqtt_port");
      return false;
    }
    if (!validUserValue(secondBytes, secondLength)) {
      Serial.println("ERR invalid mqtt_user");
      return false;
    }
    if (!validUserValue(thirdBytes, thirdLength) || (secondLength == 0 && thirdLength != 0)) {
      Serial.println("ERR invalid mqtt_pass");
      return false;
    }
  } else if (group == ConfigGroup::OTA) {
    if (!validOtaPassValue(firstBytes, firstLength)) {
      Serial.println("ERR invalid ota_password");
      return false;
    }
  } else if (group == ConfigGroup::FLOOR) {
    if (!validFloorIdValue(firstBytes, firstLength)) {
      Serial.println("ERR invalid floor_id");
      return false;
    }
    if (!validFloorNameValue(secondBytes, secondLength)) {
      Serial.println("ERR invalid floor_name");
      return false;
    }
  } else {
    Serial.println("ERR syntax");
    return false;
  }

  if (configStatus == ConfigStatus::MISSING) {
    memset(candidateRecord, 0, CONFIG_RECORD_SIZE);
    memcpy(candidateRecord, CONFIG_MAGIC, 4);
    write16LE(candidateRecord + 4, CONFIG_SCHEMA_VERSION);
    write16LE(candidateRecord + 6, CONFIG_RECORD_SIZE);
  } else {
    memcpy(candidateRecord, committedRecord, CONFIG_RECORD_SIZE);
  }

  if (group == ConfigGroup::WIFI) {
    copyRecordSlot(candidateRecord, CFG_WIFI_SSID_OFFSET, CFG_WIFI_SSID_SIZE, first);
    copyRecordSlot(candidateRecord, CFG_WIFI_PASS_OFFSET, CFG_WIFI_PASS_SIZE, second);
  } else if (group == ConfigGroup::MQTT) {
    copyRecordSlot(candidateRecord, CFG_MQTT_HOST_OFFSET, CFG_MQTT_HOST_SIZE, first);
    write16LE(candidateRecord + CFG_MQTT_PORT_OFFSET, port);
    copyRecordSlot(candidateRecord, CFG_MQTT_USER_OFFSET, CFG_MQTT_USER_SIZE, second);
    copyRecordSlot(candidateRecord, CFG_MQTT_PASS_OFFSET, CFG_MQTT_PASS_SIZE, third);
  } else if (group == ConfigGroup::OTA) {
    copyRecordSlot(candidateRecord, CFG_OTA_PASS_OFFSET, CFG_OTA_PASS_SIZE, first);
  } else {
    copyRecordSlot(candidateRecord, CFG_FLOOR_ID_OFFSET, CFG_FLOOR_ID_SIZE, first);
    copyRecordSlot(candidateRecord, CFG_FLOOR_NAME_OFFSET, CFG_FLOOR_NAME_SIZE, second);
  }

  uint32_t presence = read32LE(candidateRecord + 8) | configGroupBit(group);
  write32LE(candidateRecord + 8, presence);
  uint32_t sequence = read32LE(candidateRecord + 12);
  write32LE(candidateRecord + 12,
    (sequence == 0 || sequence == 0xFFFFFFFFUL) ? 1UL : sequence + 1UL);
  memset(candidateRecord + CFG_RESERVED_OFFSET, 0, CFG_RESERVED_SIZE);
  write32LE(candidateRecord + CFG_CRC_OFFSET,
    crc32Compute(candidateRecord, CFG_CRC_OFFSET));
  if (!validRecord(candidateRecord)) {
    Serial.println("ERR syntax");
    return false;
  }

  if (LittleFS.exists(CONFIG_TMP_PATH) && !LittleFS.remove(CONFIG_TMP_PATH)) {
    Serial.println("ERR storage_write");
    return false;
  }
  File file = LittleFS.open(CONFIG_TMP_PATH, "w");
  if (!file) {
    Serial.println("ERR storage_write");
    return false;
  }
  size_t written = file.write(candidateRecord, CONFIG_RECORD_SIZE);
  file.flush();
  file.close();
  if (written != CONFIG_RECORD_SIZE) {
    Serial.println("ERR storage_write");
    return false;
  }
  if (!verifyRecordFile(CONFIG_TMP_PATH, candidateRecord)) {
    Serial.println("ERR storage_verify");
    return false;
  }
  if (!LittleFS.rename(CONFIG_TMP_PATH, CONFIG_PATH)) {
    Serial.println("ERR storage_rename");
    return false;
  }

  // A successful rename is the commit point: flash now contains the candidate.
  // Latch the new identity and inactive state before verifying the committed file.
  pendingReboot = true;
  forceFansOff();
  stopNetworkServices();
  memcpy(committedRecord, candidateRecord, CONFIG_RECORD_SIZE);
  configStatus = read32LE(committedRecord + 8) == 0x0FUL
    ? ConfigStatus::COMPLETE : ConfigStatus::PARTIAL;
  if (!verifyRecordFile(CONFIG_PATH, candidateRecord)) {
    // Never resume the old identity: the candidate is already committed.
    Serial.println("ERR storage_verify_committed");
    return false;
  }

  Serial.printf("OK %s saved; REBOOT to apply\n", configGroupName(group));
  return true;
}

// ============ HELPERS ============

const char* modeStr(Mode m) {
  switch (m) {
    case Mode::VENT: return "VENT";
    case Mode::COOL: return "COOL";
    default:         return "OFF";
  }
}

const char* orientStr(Orient o) {
  return o == Orient::A_IN ? "A_IN" : "B_IN";
}

void publishRetained(const String& topic, const String& payload) {
  client.publish(topic, payload, true, 0);
}

void publishState() {
  if (!client.connected()) return;
  publishRetained(TOPIC_STATE_MODE, String(modeStr(mode)));
  publishRetained(TOPIC_STATE_LEVEL, String(targetLevel));
  publishRetained(TOPIC_STATE_ORIENT, String(orientStr(orientation)));
}

void message_received(String &topic, String &message) {
  mqttReceived.push(topic, message);
}

void showLevelBar(int level);  // defined in LOCAL UI below

// ============ FAN CONTROL ============

// A_ON and B_ON are tied to PIN_ON (both sides always switch together).
// Logic is inverted on this pin: LOW = fans on, HIGH = fans off.
void setPower(bool on) {
  digitalWrite(PIN_ON, on ? LOW : HIGH);
}

bool otaBegun = false;
bool otaNetworkReady = false;
unsigned long otaLastBeginAttempt = 0;

bool otaNetworkUsable() {
  return networkStatus == NetworkStatus::READY && otaNetworkReady && configActive() &&
    WiFi.status() == WL_CONNECTED && client.connected();
}

// serviceOta() and stopOta() run only from main-loop context, never from
// callbacks or ISRs. The core end() dereferences _udp_ota unconditionally.
// otaBegun tracks begin() calls, including failed listens; the core has already
// allocated/ref'd _udp_ota on that path, so end() remains safe.
void stopOta() {
  if (!otaBegun) return;  // never call end() before the first begin()
  ArduinoOTA.end();       // closes UDP, stops mDNS and resets OTA state
  otaBegun = false;
}

void startOta() {
  if (!otaNetworkUsable()) {
    otaNetworkReady = false;
    stopOta();
    return;
  }
  if (mode != Mode::OFF) {
    stopOta();
    return;
  }
  if (otaBegun) return;
  ArduinoOTA.begin();
  otaBegun = true;
  otaLastBeginAttempt = millis();
}

void serviceOta() {
  startOta();
  if (!otaBegun) return;

  // Core 3.1.2 begin() returns immediately when _initialized, regardless of
  // _state, so this cannot disrupt an active transfer. After a failed listen,
  // _initialized is false and begin() unrefs the old context before retrying.
  if (millis() - otaLastBeginAttempt >= OTABEGIN_RETRY_MS) {
    if (!otaNetworkUsable()) {
      otaNetworkReady = false;
      stopOta();
      return;
    }
    if (mode != Mode::OFF) {
      stopOta();
      return;
    }
    ArduinoOTA.begin();
    otaLastBeginAttempt = millis();
  }

  if (!otaNetworkUsable()) {
    otaNetworkReady = false;
    stopOta();
    return;
  }
  if (mode != Mode::OFF) {
    stopOta();
    return;
  }
  ArduinoOTA.handle();
}

void applyOrientationPins() {
  // A_IN: side A inwards (A_DIR=0), side B outwards (B_DIR=1)
  digitalWrite(PIN_A_DIR, orientation == Orient::A_IN ? LOW : HIGH);
  digitalWrite(PIN_B_DIR, orientation == Orient::A_IN ? HIGH : LOW);
}

void forceFansOff() {
  mode = Mode::OFF;
  targetSpeed = 0;
  currentSpeed = 0;
  setPower(false);
  analogWrite(PIN_PWM, 0);
  showDutyCycle = false;
}

void changeMode(Mode m) {
  // Close the listener before the equality return or any fan operation, including
  // repeated VENT/COOL commands.
  if (m != Mode::OFF) stopOta();
  if (!configActive()) {
    forceFansOff();
    return;
  }
  if (m == mode) return;
  Mode prev = mode;
  bool wasOff = (prev == Mode::OFF);
  mode = m;

  if (m == Mode::OFF) {
    setPower(false);
  } else {
    if (m == Mode::VENT) {
      lastSwitchTime = millis();
    }
    if (wasOff) {
      // Fresh start: set direction first, then soft-start the fans.
      // (Never power on at full duty — the controller needs the ramp.)
      applyOrientationPins();
      currentSpeed = 0;
      lastStepTime = millis();
      setPower(true);
    } else if (prev == Mode::VENT && m == Mode::COOL) {
      // COOL direction comes from HA and may be opposite to the current VENT
      // direction: power gap + soft start, like a direction flip.
      setPower(false);
      delay(ORIENT_GAP_MS);
      applyOrientationPins();
      currentSpeed = 0;
      lastStepTime = millis();
      setPower(true);
    }
    // COOL -> VENT while running: keep power and orientation.
  }

  showDutyCycle = (m != Mode::OFF);
  lastModeChangeTime = millis();
  if (displayConnected) {
    display.clear();
    display.print(modeStr(m));
  }
  Serial.printf("Mode: %s\n", modeStr(m));
  publishState();
}

void requestOrientation(Orient o) {
  if (!configActive()) {
    forceFansOff();
    return;
  }
  if (o == orientation) return;
  orientation = o;

  if (mode == Mode::OFF) {
    applyOrientationPins();
  } else {
    // Brief power-off gap so the controller never sees a mixed state,
    // then soft-start from 0 — fans must never switch on at full duty.
    setPower(false);
    delay(ORIENT_GAP_MS);
    applyOrientationPins();
    currentSpeed = 0;
    lastStepTime = millis();
    setPower(true);
  }

  if (mode == Mode::VENT) {
    lastSwitchTime = millis();
  }
  Serial.printf("Orientation: %s\n", orientStr(orientation));
  publishState();
}

void setLevel(int lvl) {
  if (!configActive()) {
    forceFansOff();
    return;
  }
  lvl = constrain(lvl, 1, 4);
  if (lvl == targetLevel) return;
  targetLevel = lvl;
  targetSpeed = LEVEL_PERCENT[lvl];
  Serial.printf("Level %d (%d%%)\n", lvl, targetSpeed);
  // User input: redraw the bar immediately (the 1 s delay in loop() is only
  // for showing the mode text after a mode change).
  if (mode != Mode::OFF) {
    if (displayConnected) showLevelBar(lvl);
    showDutyCycle = false;
  }
  publishState();
}

// ESP8266: plain analogWrite, 8-bit range (0..255), frequency set in setup.
void fanPwmWrite(uint32_t duty) {
  analogWrite(PIN_PWM, duty);
}

// Soft start / step-down ramp-up profile: 100 ms/step for 0-30 %,
// 50 ms/step for 30-50 %, 10 ms/step for 50-100 %. Step-down: 10 ms/step.
void stepSpeed() {
  if (currentSpeed == targetSpeed) return;
  unsigned long rate = 10UL;
  if (currentSpeed < targetSpeed) {
    if (currentSpeed < 30) rate = 100UL;
    else if (currentSpeed < 50) rate = 50UL;
  }
  if (millis() - lastStepTime < rate) return;
  lastStepTime = millis();
  currentSpeed += (currentSpeed < targetSpeed) ? 1 : -1;
  fanPwmWrite((uint32_t)currentSpeed * FAN_PWM_FULL / 100);
}

// ============ TELEMETRY ============

void readVoltage() {
  if (!client.connected()) return;

  long sum = 0;
  for (int i = 0; i < 10; i++) {
    sum += analogRead(PIN_V_FB);
    delay(1);
  }
  float volts = (sum / 10.0f) * VOLTAGE_PER_COUNT;
  lastVoltage = volts;
  // No constant V_FB serial logging: the divider is not wired yet. Voltage is
  // published to MQTT and shown on demand via the STATUS command.

  bool newFault = (mode != Mode::OFF) && (volts < FAULT_VOLTAGE);
  publishRetained(TOPIC_STATE_VOLT, String(volts, 2));
  if (newFault != fault) {
    fault = newFault;
    publishRetained(TOPIC_STATE_FAULT, fault ? "ON" : "OFF");
    Serial.printf("Fault %s (%.2f V)\n", fault ? "ON" : "OFF", volts);
  }
}

// ============ LOCAL UI ============

bool buttonPressed() {
  bool retValue = false;
  int buttonState = digitalRead(PIN_BUTTON);
  if (millis() - buttonLastPressed > DEBOUNCE && buttonState == LOW && buttonStateLast == HIGH) {
    retValue = true;
    buttonLastPressed = millis();
  }
  buttonStateLast = buttonState;
  return retValue;
}

int rotary() {
  int rotaryState1 = digitalRead(PIN_ROTARY_1);
  int rotaryState2 = digitalRead(PIN_ROTARY_2);
  int retValue = STATIC;
  if (rotaryState1 == LOW && rotaryStateLast1 == HIGH) {
    if (rotaryState2 == HIGH) {
      retValue = CW;
    } else if (rotaryState2 == LOW) {
      retValue = CCW;
    }
  }
  rotaryStateLast1 = rotaryState1;
  return retValue;
}

void setDisplayBrightness(int b) {
  b = constrain(b, 0, 15);
  if (displayConnected) display.setBrightness(b);
}

// Bar scale: level n lights the right two vertical segments (B and C, bits 1+2)
// of the n rightmost digits. Digit index 3 is the rightmost on this display.
void showLevelBar(int level) {
  if (!displayConnected) return;
  display.clear();
  for (int i = 0; i < constrain(level, 0, 4); i++) {
    display.illuminateChar(0b00000000000110, 3 - i);  // segments B + C
  }
  display.updateDisplay();
}

void wakeDisplay() {
  showDutyCycle = false;
  if (displayConnected) {
    if (mode == Mode::OFF) {
      display.clear();
      display.print("OFF");
    } else {
      showLevelBar(targetLevel);
    }
    if (!display.displayOn()) {
      displayConnected = false;
      Serial.println("Display lost (wake failed) - continuing without display");
    }
  }
  displayAwake = true;
}

// ============ SERIAL COMMANDS ============

void logPins(const char* why) {
  // PIN_ON is active LOW — print the logical level (1 = fans on)
  int onLogical = (digitalRead(PIN_ON) == LOW) ? 1 : 0;
  Serial.printf("[pins/%s] ON=%d A_DIR=%d B_DIR=%d pwm_duty=%ld\n", why,
    onLogical, digitalRead(PIN_A_DIR), digitalRead(PIN_B_DIR),
    (long)((uint32_t)currentSpeed * FAN_PWM_FULL / 100));
}

void printEscapedValue(const char* label, const char* value) {
  Serial.print(label);
  if (!value) {
    Serial.print("<unset>");
  } else {
    const uint8_t* p = reinterpret_cast<const uint8_t*>(value);
    while (*p) {
      if (*p >= 0x20 && *p <= 0x7E) {
        if (*p == '\\') Serial.print("\\\\");
        else Serial.write(*p);
      } else {
        Serial.printf("\\x%02X", *p);
      }
      p++;
    }
  }
  Serial.println();
}

void printGroupList(bool present) {
  Serial.print(present ? "groups_present=" : "groups_missing=");
  bool any = false;
  for (uint8_t i = 0; i < 4; i++) {
    ConfigGroup group = (ConfigGroup)i;
    if (recordHasGroup(committedRecord, group) == present) {
      if (any) Serial.print(',');
      Serial.print(configGroupName(group));
      any = true;
    }
  }
  if (!any) Serial.print("none");
  Serial.println();
}

void printConfig() {
  Serial.printf("config=%s pending_reboot=%s sequence=%lu sw_version=%s\n",
    configStatusStr(), pendingReboot ? "yes" : "no",
    (unsigned long)read32LE(committedRecord + 12), SW_VERSION);
  printGroupList(true);
  printGroupList(false);
  bool wifi = recordHasGroup(committedRecord, ConfigGroup::WIFI);
  bool mqtt = recordHasGroup(committedRecord, ConfigGroup::MQTT);
  bool ota = recordHasGroup(committedRecord, ConfigGroup::OTA);
  bool floor = recordHasGroup(committedRecord, ConfigGroup::FLOOR);
  printEscapedValue("ssid=", wifi ? recordString(CFG_WIFI_SSID_OFFSET) : nullptr);
  Serial.printf("wifi_pass=%s\n",
    wifi && recordString(CFG_WIFI_PASS_OFFSET)[0] ? "<set>" : "<unset>");
  printEscapedValue("mqtt_host=", mqtt ? recordString(CFG_MQTT_HOST_OFFSET) : nullptr);
  if (mqtt) Serial.printf("mqtt_port=%u\n",
    (unsigned int)read16LE(committedRecord + CFG_MQTT_PORT_OFFSET));
  else Serial.println("mqtt_port=<unset>");
  printEscapedValue("mqtt_user=", mqtt ? recordString(CFG_MQTT_USER_OFFSET) : nullptr);
  Serial.printf("mqtt_pass=%s\n",
    mqtt && recordString(CFG_MQTT_PASS_OFFSET)[0] ? "<set>" : "<unset>");
  Serial.printf("ota_password=%s\n",
    ota && recordString(CFG_OTA_PASS_OFFSET)[0] ? "<set>" : "<unset>");
  printEscapedValue("floor_id=", floor ? recordString(CFG_FLOOR_ID_OFFSET) : nullptr);
  printEscapedValue("floor_name=", floor ? recordString(CFG_FLOOR_NAME_OFFSET) : nullptr);
}

void printStatus() {
  Serial.println("----- STATUS -----");
  Serial.printf("mode=%s orientation=%s\n", modeStr(mode), orientStr(orientation));
  Serial.printf("level=%d (%d%%) current=%d pwm_duty=%ld\n", targetLevel, targetSpeed,
    currentSpeed, (long)((uint32_t)currentSpeed * FAN_PWM_FULL / 100));
  Serial.printf("voltage=%.2f V fault=%s display=%s uptime=%lus\n",
    lastVoltage, fault ? "ON" : "OFF", displayConnected ? "yes" : "no", millis() / 1000);
  Serial.printf("sw_version=%s config=%s pending_reboot=%s network=%s ip=",
    SW_VERSION, configStatusStr(), pendingReboot ? "yes" : "no", networkStatusStr());
  if (WiFi.status() == WL_CONNECTED) Serial.println(WiFi.localIP().toString());
  else Serial.println("unset");
  logPins("status");
  Serial.println("------------------");
}

void printHelp() {
  Serial.println("commands: SET WIFI \"<ssid>\" \"<pass>\" | SET MQTT \"<host>\" <port> \"<user>\" \"<pass>\"");
  Serial.println("SET OTA \"<pass>\" | SET FLOOR \"<id>\" \"<name>\" | CONFIG | FACTORY_RESET CONFIRM");
  Serial.println("REBOOT | HELP | STATUS | OFF | VENT | COOL | A_IN | A_OUT | B_IN | B_OUT | LEVEL <1-4>");
  Serial.println("WARNING: terminal scrollback and shell history can capture typed commands; clear them after provisioning.");
}

bool serialSpace(char c) {
  return c == ' ' || c == '\t';
}

int tokenizeSerialLine(char* line, SerialToken* tokens) {
  char* readPtr = line;
  char* writePtr = line;
  int count = 0;
  while (true) {
    while (serialSpace(*readPtr)) readPtr++;
    if (*readPtr == '\0') return count;
    if (count >= 8) return -1;
    tokens[count].text = writePtr;
    tokens[count].quoted = false;
    if (*readPtr == '"') {
      tokens[count].quoted = true;
      readPtr++;
      bool closed = false;
      while (*readPtr) {
        char c = *readPtr++;
        if (c == '"') {
          closed = true;
          break;
        }
        if (c == '\\') {
          char escaped = *readPtr++;
          if (escaped != '\\' && escaped != '"') return -1;
          *writePtr++ = escaped;
        } else {
          *writePtr++ = c;
        }
      }
      if (!closed || (*readPtr && !serialSpace(*readPtr))) return -1;
    } else {
      while (*readPtr && !serialSpace(*readPtr)) {
        if (*readPtr == '"') return -1;
        *writePtr++ = *readPtr++;
      }
    }
    if (*readPtr) readPtr++;
    *writePtr++ = '\0';
    count++;
  }
}

void uppercaseToken(char* text) {
  for (char* p = text; *p; p++) {
    if (*p >= 'a' && *p <= 'z') *p = (char)(*p - 'a' + 'A');
  }
}

bool parsePortToken(const SerialToken& token, uint16_t& result) {
  if (token.quoted || !token.text[0]) return false;
  uint32_t value = 0;
  for (const char* p = token.text; *p; p++) {
    if (*p < '0' || *p > '9') return false;
    uint8_t digit = (uint8_t)(*p - '0');
    if (value > (65535UL - digit) / 10UL) return false;
    value = value * 10UL + digit;
  }
  if (value == 0 || value > 65535UL) return false;
  result = (uint16_t)value;
  return true;
}

bool requireModeOff() {
  if (mode == Mode::OFF) return true;
  Serial.println("ERR mode_not_off");
  return false;
}

bool requireActiveConfig() {
  if (configActive()) return true;
  Serial.println("ERR config_inactive");
  return false;
}

void factoryReset() {
  // Once reset is confirmed, no failure may leave the old config active.
  configStatus = ConfigStatus::MOUNT_ERROR;
  pendingReboot = true;
  forceFansOff();
  stopNetworkServices();
  if (!LittleFS.format()) {
    Serial.println("ERR storage_format");
    return;
  }
  LittleFS.end();
  LittleFSConfig cfg(false);
  if (!LittleFS.setConfig(cfg) || !LittleFS.begin() ||
      LittleFS.exists(CONFIG_PATH) || LittleFS.exists(CONFIG_TMP_PATH)) {
    Serial.println("ERR storage_format");
    return;
  }
  memset(committedRecord, 0, sizeof(committedRecord));
  memset(candidateRecord, 0, sizeof(candidateRecord));
  configStatus = ConfigStatus::MISSING;
  Serial.println("OK factory_reset; rebooting");
  forceFansOff();
  stopNetworkServices();
  delay(100);  // let retained offline/disconnect traffic settle before reset
  pendingReboot = false;
  Serial.flush();
  ESP.restart();
}

void handleSetCommand(SerialToken* tokens, int count) {
  if (count < 2) {
    Serial.println("ERR args");
    return;
  }
  uppercaseToken(tokens[1].text);
  ConfigGroup group;
  int expected = 0;
  if (strcmp(tokens[1].text, "WIFI") == 0) {
    group = ConfigGroup::WIFI;
    expected = 4;
  } else if (strcmp(tokens[1].text, "MQTT") == 0) {
    group = ConfigGroup::MQTT;
    expected = 6;
  } else if (strcmp(tokens[1].text, "OTA") == 0) {
    group = ConfigGroup::OTA;
    expected = 3;
  } else if (strcmp(tokens[1].text, "FLOOR") == 0) {
    group = ConfigGroup::FLOOR;
    expected = 4;
  } else {
    Serial.println("ERR syntax");
    return;
  }
  if (count != expected) {
    Serial.println("ERR args");
    return;
  }
  bool quoted = false;
  if (group == ConfigGroup::MQTT) {
    quoted = tokens[2].quoted && tokens[4].quoted && tokens[5].quoted;
  } else if (group == ConfigGroup::OTA) {
    quoted = tokens[2].quoted;
  } else {
    quoted = tokens[2].quoted && tokens[3].quoted;
  }
  if (!quoted) {
    Serial.println("ERR syntax");
    return;
  }
  if (!requireModeOff()) return;
  if (configStatus == ConfigStatus::CORRUPT) {
    Serial.println("ERR factory_reset_required");
    return;
  }
  if (configStatus == ConfigStatus::MOUNT_ERROR) {
    Serial.println("ERR mount_failed");
    return;
  }

  if (group == ConfigGroup::WIFI) {
    saveConfigGroup(group, tokens[2].text, 0, tokens[3].text, nullptr);
  } else if (group == ConfigGroup::MQTT) {
    uint16_t port;
    if (!parsePortToken(tokens[3], port)) {
      Serial.println("ERR invalid mqtt_port");
      return;
    }
    saveConfigGroup(group, tokens[2].text, port, tokens[4].text, tokens[5].text);
  } else if (group == ConfigGroup::OTA) {
    saveConfigGroup(group, tokens[2].text, 0, nullptr, nullptr);
  } else {
    saveConfigGroup(group, tokens[2].text, 0, tokens[3].text, nullptr);
  }
}

void handleSerialLine(char* line) {
  SerialToken tokens[8];
  int count = tokenizeSerialLine(line, tokens);
  if (count < 0) {
    Serial.println("ERR syntax");
    return;
  }
  if (count == 0) return;
  uppercaseToken(tokens[0].text);
  const char* command = tokens[0].text;

  if (strcmp(command, "SET") == 0) {
    handleSetCommand(tokens, count);
  } else if (strcmp(command, "CONFIG") == 0) {
    if (count != 1) Serial.println("ERR args");
    else printConfig();
  } else if (strcmp(command, "FACTORY_RESET") == 0) {
    if (count > 1) uppercaseToken(tokens[1].text);
    if (count != 2 || strcmp(tokens[1].text, "CONFIRM") != 0) {
      Serial.println("ERR usage: FACTORY_RESET CONFIRM");
    } else if (requireModeOff()) {
      factoryReset();
    }
  } else if (strcmp(command, "REBOOT") == 0) {
    if (count != 1) {
      Serial.println("ERR args");
      return;
    }
    if (!requireModeOff()) return;
    Serial.println("OK rebooting");
    forceFansOff();
    stopNetworkServices();
    delay(100);  // let retained offline/disconnect traffic settle before reset
    Serial.flush();
    ESP.restart();
  } else if (strcmp(command, "HELP") == 0) {
    if (count != 1) Serial.println("ERR args");
    else printHelp();
  } else if (strcmp(command, "STATUS") == 0) {
    if (count != 1) Serial.println("ERR args");
    else printStatus();
  } else if (strcmp(command, "OFF") == 0) {
    if (count != 1) Serial.println("ERR args");
    else if (configActive()) changeMode(Mode::OFF);
    else forceFansOff();
  } else if (strcmp(command, "VENT") == 0 || strcmp(command, "COOL") == 0) {
    if (count != 1) {
      Serial.println("ERR args");
      return;
    }
    if (requireActiveConfig()) {
      changeMode(strcmp(command, "VENT") == 0 ? Mode::VENT : Mode::COOL);
    }
  } else if (strcmp(command, "A_IN") == 0 || strcmp(command, "A_OUT") == 0 ||
      strcmp(command, "B_IN") == 0 || strcmp(command, "B_OUT") == 0) {
    if (count != 1) {
      Serial.println("ERR args");
      return;
    }
    if (requireActiveConfig()) {
      bool sideAIn = strcmp(command, "A_IN") == 0 || strcmp(command, "B_OUT") == 0;
      requestOrientation(sideAIn ? Orient::A_IN : Orient::B_IN);
    }
  } else if (strcmp(command, "LEVEL") == 0) {
    if (count != 2) {
      Serial.println("ERR args");
      return;
    }
    if (!requireActiveConfig()) return;
    uint16_t level;
    if (!parsePortToken(tokens[1], level) || level < 1 || level > 4) {
      Serial.println("ERR invalid level");
      return;
    }
    setLevel(level);
  } else {
    Serial.println("ERR unknown command; type HELP");
  }
}

void initSerialReader() {
  serialLineLength = 0;
  serialDiscard = false;
  serialTimeoutDiscard = false;
  serialLastByteTime = millis();
}

void checkSerialLineTimeout(unsigned long now) {
  if (serialTimeoutDiscard || (serialLineLength == 0 && !serialDiscard)) return;
  if (now - serialLastByteTime < SERIAL_INTER_BYTE_TIMEOUT_MS) return;
  Serial.println("ERR line_timeout");
  serialLineLength = 0;
  // Discard through the next newline so a delayed suffix cannot become a command.
  serialDiscard = true;
  serialTimeoutDiscard = true;
  serialLastByteTime = now;
}

void serviceSerial() {
  // Use the previous byte's timestamp before consuming anything, including CR/LF.
  checkSerialLineTimeout(millis());
  uint8_t budget = 0;
  while (budget < SERIAL_READ_BUDGET && Serial.available() > 0) {
    checkSerialLineTimeout(millis());
    budget++;
    int incoming = Serial.read();
    if (incoming < 0) break;
    char c = (char)incoming;
    serialLastByteTime = millis();
    if (c == '\r' || c == '\n') {
      bool discard = serialDiscard;
      serialDiscard = false;
      serialTimeoutDiscard = false;
      if (!discard) {
        serialLine[serialLineLength] = '\0';
        if (serialLineLength > 0) handleSerialLine(serialLine);
      }
      serialLineLength = 0;
      continue;
    }
    if (serialDiscard) continue;
    if (c == '\0' || ((uint8_t)c < 0x20 && c != '\t') || (uint8_t)c == 0x7F) {
      serialLineLength = 0;
      serialDiscard = true;
      Serial.println("ERR syntax");
      continue;
    }
    if (serialLineLength >= SERIAL_LINE_BYTES - 1) {
      serialLineLength = 0;
      serialDiscard = true;
      Serial.println("ERR line_too_long");
      continue;
    }
    serialLine[serialLineLength++] = c;
  }
}

// ============ MQTT AND NETWORK ============

void buildRuntimeIdentity() {
  runtimeFloorId = recordString(CFG_FLOOR_ID_OFFSET);
  runtimeFloorName = recordString(CFG_FLOOR_NAME_OFFSET);
  baseTopic = String("homevent/") + runtimeFloorId;
  objId = String("homevent_") + runtimeFloorId;
  for (size_t i = 0; i < objId.length(); i++) {
    if (objId[i] == '-') objId[i] = '_';
  }
  otaHostname = String("homevent-") + runtimeFloorId;
  clientId = objId + "-" + WiFi.macAddress();

  TOPIC_SET_MODE = baseTopic + "/set/mode";
  TOPIC_SET_LEVEL = baseTopic + "/set/level";
  TOPIC_SET_ORIENT = baseTopic + "/set/orientation";
  TOPIC_SET_BRIGHT = baseTopic + "/set/brightness";
  TOPIC_STATE_MODE = baseTopic + "/state/mode";
  TOPIC_STATE_LEVEL = baseTopic + "/state/level";
  TOPIC_STATE_ORIENT = baseTopic + "/state/orientation";
  TOPIC_STATE_VOLT = baseTopic + "/state/voltage";
  TOPIC_STATE_ONLINE = baseTopic + "/state/online";
  TOPIC_STATE_FAULT = baseTopic + "/state/fault";
  TOPIC_STATE_NODE = baseTopic + "/state/node";
  SUB_TOPIC = baseTopic + "/set/#";
}

void configureRuntimeNetwork() {
  net.setTimeout(MQTT_TIMEOUT_MS);
  client.setTimeout(MQTT_TIMEOUT_MS);
  client.begin(recordString(CFG_MQTT_HOST_OFFSET),
    read16LE(committedRecord + CFG_MQTT_PORT_OFFSET), net);
  client.setCleanSession(false);
  client.onMessage(message_received);
  client.setWill(TOPIC_STATE_ONLINE.c_str(), "offline", true, 0);
}

String jsonEscape(const String& value) {
  static const char hex[] = "0123456789ABCDEF";
  String escaped;
  for (size_t i = 0; i < value.length(); i++) {
    uint8_t c = (uint8_t)value[i];
    if (c == '"' || c == '\\') {
      escaped += '\\';
      escaped += (char)c;
    } else if (c < 0x20) {
      escaped += "\\u00";
      escaped += hex[c >> 4];
      escaped += hex[c & 0x0F];
    } else {
      escaped += (char)c;
    }
  }
  return escaped;
}

String deviceJson() {
  String name = String("Ventilation ") + runtimeFloorName;
  return String("{\"identifiers\":[\"") + jsonEscape(objId) + "\"],"
    "\"name\":\"" + jsonEscape(name) + "\","
    "\"model\":\"home_ventilation\","
    "\"sw_version\":\"" + jsonEscape(String(SW_VERSION)) + "\","
    "\"manufacturer\":\"generic\"}";
}

void publishDiscoveryEntity(const char* component, const char* suffix,
  const char* name, const String& stateTopic, const String& commandTopic,
  const char* optionsJson, const char* extraJson) {
  String objectId = objId + "_" + suffix;
  String payload = String("{\"name\":\"") + jsonEscape(String(name)) + "\","
    "\"unique_id\":\"" + jsonEscape(objectId) + "\","
    "\"object_id\":\"" + jsonEscape(objectId) + "\","
    "\"state_topic\":\"" + jsonEscape(stateTopic) + "\"";
  if (commandTopic.length()) {
    payload += ",\"command_topic\":\"" + jsonEscape(commandTopic) + "\"";
  }
  if (optionsJson) payload += ",\"options\":" + String(optionsJson);
  if (extraJson) payload += "," + String(extraJson);
  payload += ",\"device\":" + deviceJson() + "}";
  String topic = String("homeassistant/") + component + "/" + objectId + "/config";
  publishRetained(topic, payload);
}

void publishDiscovery() {
  publishDiscoveryEntity("select", "mode", "Mode", TOPIC_STATE_MODE,
    TOPIC_SET_MODE, "[\"OFF\",\"VENT\",\"COOL\"]", "\"icon\":\"mdi:ventilation\"");
  publishDiscoveryEntity("select", "orient", "Airflow orientation", TOPIC_STATE_ORIENT,
    TOPIC_SET_ORIENT, "[\"A_IN\",\"B_IN\"]", "\"icon\":\"mdi:swap-horizontal\"");
  publishDiscoveryEntity("select", "level", "Fan level", TOPIC_STATE_LEVEL,
    TOPIC_SET_LEVEL, "[\"1\",\"2\",\"3\",\"4\"]", "\"icon\":\"mdi:fan\"");
  publishDiscoveryEntity("sensor", "volt", "Fan supply voltage", TOPIC_STATE_VOLT,
    "", nullptr,
    "\"device_class\":\"voltage\",\"state_class\":\"measurement\",\"unit_of_measurement\":\"V\"");
  publishDiscoveryEntity("binary_sensor", "online", "Online", TOPIC_STATE_ONLINE,
    "", nullptr,
    "\"payload_on\":\"online\",\"payload_off\":\"offline\",\"device_class\":\"connectivity\"");
  publishDiscoveryEntity("binary_sensor", "fault", "Fan fault", TOPIC_STATE_FAULT,
    "", nullptr,
    "\"payload_on\":\"ON\",\"payload_off\":\"OFF\",\"device_class\":\"problem\"");
}

bool publishNode(uint32_t ip) {
  if (!client.connected()) return false;
  String ipString = IPAddress(ip).toString();
  String payload = String("{\"floor_id\":\"") + jsonEscape(runtimeFloorId) + "\","
    "\"sw_version\":\"" + jsonEscape(String(SW_VERSION)) + "\","
    "\"ip\":\"" + jsonEscape(ipString) + "\","
    "\"ota_port\":" + String(OTA_PORT) + ","
    "\"hostname\":\"" + jsonEscape(otaHostname) + "\"}";
  return client.publish(TOPIC_STATE_NODE, payload, true, 0);
}

void handleCommand(const String& topic, const String& msg) {
  if (!configActive()) return;
  if (topic == TOPIC_SET_MODE) {
    if (msg == "OFF") changeMode(Mode::OFF);
    else if (msg == "VENT") changeMode(Mode::VENT);
    else if (msg == "COOL") changeMode(Mode::COOL);
  } else if (topic == TOPIC_SET_LEVEL) {
    if (msg == "1") setLevel(1);
    else if (msg == "2") setLevel(2);
    else if (msg == "3") setLevel(3);
    else if (msg == "4") setLevel(4);
  } else if (topic == TOPIC_SET_ORIENT) {
    if (msg == "A_IN") requestOrientation(Orient::A_IN);
    else if (msg == "B_IN") requestOrientation(Orient::B_IN);
  } else if (topic == TOPIC_SET_BRIGHT) {
    setDisplayBrightness(msg.toInt());
  }
}

void drainMqttQueue() {
  while (configActive() && client.connected() && !mqttReceived.isEmpty()) {
    String t, m;
    mqttReceived.pop(t, m);
    handleCommand(t, m);
  }
}

void enterBackoff(NetworkStatus status) {
  // READY is the only OTA-ready state; every backoff/loss path closes OTA.
  otaNetworkReady = false;
  stopOta();
  networkStatus = status;
  networkStateSince = millis();
}

void increaseBackoff() {
  if (backoffMs >= BACKOFF_CEILING_MS) {
    backoffMs = BACKOFF_CEILING_MS;
  } else {
    backoffMs *= 2UL;
    if (backoffMs > BACKOFF_CEILING_MS) backoffMs = BACKOFF_CEILING_MS;
  }
}

void startWifiAttempt() {
  otaNetworkReady = false;
  stopOta();
  if (!configActive()) return;
  WiFi.mode(WIFI_STA);
  const char* pass = recordString(CFG_WIFI_PASS_OFFSET);
  if (pass[0]) WiFi.begin(recordString(CFG_WIFI_SSID_OFFSET), pass);
  else WiFi.begin(recordString(CFG_WIFI_SSID_OFFSET));
  networkStatus = NetworkStatus::WIFI_CONNECTING;
  networkStateSince = millis();
}

size_t mqttConnectPacketSize() {
  const char* user = recordString(CFG_MQTT_USER_OFFSET);
  const char* pass = recordString(CFG_MQTT_PASS_OFFSET);
  size_t remaining = 10 + clientId.length() + 2;
  remaining += TOPIC_STATE_ONLINE.length() + 2 + strlen("offline") + 2;
  if (user[0] || pass[0]) {
    remaining += strlen(user) + 2;
    if (pass[0]) remaining += strlen(pass) + 2;
  }
  size_t headerSize = 1;
  size_t encodedRemaining = remaining;
  do {
    headerSize++;
    encodedRemaining /= 128;
  } while (encodedRemaining > 0);
  return headerSize + remaining;
}

void attemptMqtt() {
  otaNetworkReady = false;
  stopOta();
  networkStatus = NetworkStatus::MQTT_ATTEMPT;
  const char* user = recordString(CFG_MQTT_USER_OFFSET);
  const char* pass = recordString(CFG_MQTT_PASS_OFFSET);
  size_t connectSize = mqttConnectPacketSize();
  if (connectSize > MQTT_WRITE_BUFFER_SIZE) {
    Serial.printf("ERR mqtt_connect_too_large: %u > %u bytes\n",
      (unsigned int)connectSize, (unsigned int)MQTT_WRITE_BUFFER_SIZE);
    net.stop();
    enterBackoff(NetworkStatus::MQTT_BACKOFF);
    return;
  }
  bool connected;
  if (user[0]) {
    connected = client.connect(clientId.c_str(), user, pass);
  } else {
    connected = client.connect(clientId.c_str());
  }
  if (!connected) {
    net.stop();
    enterBackoff(NetworkStatus::MQTT_BACKOFF);
    return;
  }

  backoffMs = BACKOFF_INITIAL_MS;
  networkStatus = NetworkStatus::READY;
  networkStateSince = millis();
  if (!client.subscribe(SUB_TOPIC.c_str())) {
    net.stop();
    enterBackoff(NetworkStatus::MQTT_BACKOFF);
    return;
  }
  publishDiscovery();
  publishRetained(TOPIC_STATE_ONLINE, "online");
  publishState();
  publishRetained(TOPIC_STATE_FAULT, fault ? "ON" : "OFF");
  publishRetained(TOPIC_STATE_VOLT, String(lastVoltage, 2));
  lastNodeIp = 0;
  uint32_t ip = WiFi.localIP();
  if (!publishNode(ip)) {
    net.stop();
    enterBackoff(NetworkStatus::MQTT_BACKOFF);
    return;
  }
  // Publish errors close MQTTClient, so this final check also covers failures
  // in the void discovery/state helpers. Do not expose OTA before every step.
  if (!configActive() || WiFi.status() != WL_CONNECTED || !client.connected()) {
    net.stop();
    enterBackoff(NetworkStatus::MQTT_BACKOFF);
    return;
  }
  lastNodeIp = ip;
  otaNetworkReady = true;
}

void serviceNetwork() {
  if (!configActive()) {
    if (networkStatus != NetworkStatus::DISABLED) stopNetworkServices();
    return;
  }
  if (networkStatus == NetworkStatus::DISABLED) {
    startWifiAttempt();
    return;
  }

  unsigned long now = millis();
  switch (networkStatus) {
    case NetworkStatus::WIFI_CONNECTING:
      if (WiFi.status() == WL_CONNECTED) {
        enterBackoff(NetworkStatus::MQTT_BACKOFF);
      } else if (now - networkStateSince >= WIFI_ATTEMPT_TIMEOUT_MS) {
        WiFi.disconnect(false, false);
        enterBackoff(NetworkStatus::WIFI_BACKOFF);
      }
      break;

    case NetworkStatus::WIFI_BACKOFF:
      if (WiFi.status() == WL_CONNECTED) {
        enterBackoff(NetworkStatus::MQTT_BACKOFF);
      } else if (now - networkStateSince >= backoffMs) {
        increaseBackoff();
        startWifiAttempt();
      }
      break;

    case NetworkStatus::MQTT_BACKOFF:
      if (WiFi.status() != WL_CONNECTED) {
        WiFi.disconnect(false, false);
        enterBackoff(NetworkStatus::WIFI_BACKOFF);
      } else if (now - networkStateSince >= backoffMs) {
        increaseBackoff();
        networkStatus = NetworkStatus::MQTT_ATTEMPT;
        networkStateSince = now;
      }
      break;

    case NetworkStatus::MQTT_ATTEMPT:
      attemptMqtt();
      break;

    case NetworkStatus::READY:
      if (WiFi.status() != WL_CONNECTED) {
        net.stop();
        WiFi.disconnect(false, false);
        enterBackoff(NetworkStatus::WIFI_BACKOFF);
        break;
      }
      if (!client.connected()) {
        net.stop();
        enterBackoff(NetworkStatus::MQTT_BACKOFF);
        break;
      }
      client.loop();
      if (!client.connected()) {
        net.stop();
        enterBackoff(NetworkStatus::MQTT_BACKOFF);
        break;
      }
      {
        uint32_t ip = WiFi.localIP();
        if (ip != lastNodeIp && publishNode(ip)) lastNodeIp = ip;
      }
      break;

    default:
      enterBackoff(NetworkStatus::WIFI_BACKOFF);
      break;
  }
}

void stopNetworkServices() {
  otaNetworkReady = false;
  stopOta();
  if (client.connected()) {
    publishRetained(TOPIC_STATE_ONLINE, "offline");
    client.disconnect();
  }
  net.stop();
  WiFi.disconnect(false, false);
  WiFi.mode(WIFI_OFF);
  networkStatus = NetworkStatus::DISABLED;
  networkStateSince = millis();
  lastNodeIp = 0;
}

// ============ SETUP & LOOP ============

void showInactiveConfig() {
  if (displayConnected) {
    display.clear();
    display.print("CFG");
  }
}

void printBootConfigInstructions() {
  if (configStatus == ConfigStatus::MISSING || configStatus == ConfigStatus::PARTIAL) {
    Serial.printf("config=%s\n", configStatusStr());
    printGroupList(false);
    Serial.println("Use SET WIFI, SET MQTT, SET OTA and SET FLOOR as needed; then REBOOT.");
  } else {
    if (configStatus == ConfigStatus::MOUNT_ERROR) Serial.println("ERR mount_failed");
    else Serial.println("ERR factory_reset_required");
    Serial.println("FACTORY_RESET CONFIRM required before provisioning.");
  }
}

void setup() {
  // Output pins (fan controller board)
  pinMode(PIN_PWM, OUTPUT);
  pinMode(PIN_ON, OUTPUT);
  pinMode(PIN_A_DIR, OUTPUT);
  pinMode(PIN_B_DIR, OUTPUT);
  digitalWrite(PIN_ON, HIGH);         // fans off (active LOW) until a mode is selected
  applyOrientationPins();            // defined direction state from the start

  analogWriteFreq(FAN_PWM_FREQ_HZ);
  analogWriteRange(255);
  analogWrite(PIN_PWM, 0);
  mode = Mode::OFF;
  targetSpeed = 0;
  currentSpeed = 0;
  showDutyCycle = false;

  // Input pins
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  pinMode(PIN_ROTARY_1, INPUT_PULLUP);
  pinMode(PIN_ROTARY_2, INPUT_PULLUP);
  buttonLastPressed = millis();
  buttonStateLast = digitalRead(PIN_BUTTON);
  rotaryStateLast1 = digitalRead(PIN_ROTARY_1);

  Serial.begin(57600);
  initSerialReader();
  Serial.println("home_ventilation starting - type HELP for serial test commands");

  WiFi.persistent(false);
  WiFi.setAutoConnect(false);
  WiFi.setAutoReconnect(false);
  WiFi.disconnect(false, false);
  WiFi.mode(WIFI_OFF);

  mountAndLoadConfig();

  // Display
  Wire.begin(PIN_SDA, PIN_SCL);
  if (display.begin()) {
    displayConnected = true;
    display.displayOn();
    display.setBrightness(15);
  } else {
    displayConnected = false;
    Serial.println("No display found on I2C - continuing without it");
  }

  if (!configActive()) {
    showInactiveConfig();
    printBootConfigInstructions();
  } else {
    buildRuntimeIdentity();
    configureRuntimeNetwork();
    targetSpeed = LEVEL_PERCENT[targetLevel];
    currentSpeed = 0;

    // Core setters do not replace an already-nonempty hostname or password,
    // even after end(); provisioning changes therefore require REBOOT (S1).
    // configActive() requires complete valid provisioning. S1 validation rejects
    // empty OTA passwords (accepted length 1..64), so startOta() never runs
    // unprovisioned.
    //
    // Residual U_FS risk: stock ArduinoOTA accepts an authenticated command 100
    // (filesystem) upload while OFF, which could target LittleFS. Authentication
    // is required for both command 0 and command 100 when a password is set, and
    // no public command-filter hook exists before Update.begin() (onStart is too
    // late). Mitigations are the mandatory OTA password, the OFF-only listener
    // window, the S4 clean-room client contract (command 0 only, enforced by
    // test), and serial reprovisioning/factory-reset as recovery. onStart(),
    // setPower(false) and Update.end() do not provide pre-begin U_FS protection.
    ArduinoOTA.setHostname(otaHostname.c_str());
    ArduinoOTA.setPort(OTA_PORT);
    ArduinoOTA.setPassword(recordString(CFG_OTA_PASS_OFFSET));
    ArduinoOTA.onStart([]() {
      setPower(false);  // defense-in-depth only; Update.begin() has already run
      Serial.println("OTA start");
    });
    ArduinoOTA.onEnd([]() { Serial.println("OTA end"); });
    ArduinoOTA.onProgress([](unsigned int p, unsigned int t) {
      if (p % 4096 == 0) Serial.printf("OTA %u/%u\n", p, t);
    });
    ArduinoOTA.onError([](ota_error_t e) { Serial.printf("OTA error %d\n", e); });
    // No direct begin: serviceOta() owns dynamic start/stop in main-loop context.

    startWifiAttempt();
    if (displayConnected) {
      display.clear();
      display.print("OFF");
    }
  }

  lastUserActivity = millis();
  Serial.println("setup completed");
}

void loop() {
  serviceSerial();
  serviceNetwork();
  drainMqttQueue();
  serviceOta();
  if (!configActive()) forceFansOff();

  // Local input: the first event while asleep only wakes the display
  int r = rotary();
  bool buttonEvent = buttonPressed();
  if (r != STATIC || buttonEvent) {
    lastUserActivity = millis();
    if (!displayAwake) {
      rotaryGuardStart = 0;
      rotaryGuardActive = false;
      wakeDisplay();  // both events consumed
      if (r != STATIC && displayConnected) {
        rotaryGuardStart = millis();
        rotaryGuardActive = true;
      }
    } else {
      if (rotaryGuardActive && millis() - rotaryGuardStart >= ROTARY_WAKE_GUARD_MS) {
        rotaryGuardActive = false;
      }
      // Rotary encoder: level +/- 1 (only while running)
      if (r != STATIC && !rotaryGuardActive && mode != Mode::OFF) {
        int next = constrain(targetLevel + (r == CW ? 1 : -1), 1, 4);
        Serial.printf("rotary %s: level %d -> %d\n", r == CW ? "CW" : "CCW", targetLevel, next);
        setLevel(next);
      }

      // Button: OFF -> VENT -> COOL -> OFF
      if (buttonEvent) {
        Serial.println("button pressed");
        Mode next = (mode == Mode::OFF) ? Mode::VENT
                   : (mode == Mode::VENT) ? Mode::COOL
                   : Mode::OFF;
        changeMode(next);
      }
    }
  }

  drainMqttQueue();

  // VENT oscillation: switch sides every 90 s
  if (mode == Mode::VENT && (millis() - lastSwitchTime) >= VENT_SWITCH_MS) {
    lastSwitchTime = millis();
    requestOrientation(orientation == Orient::A_IN ? Orient::B_IN : Orient::A_IN);
  }

  // Soft start / step down
  stepSpeed();

  // Display: blank after 30 s without local input
  if (displayConnected && displayAwake && millis() - lastUserActivity >= DISPLAY_TIMEOUT_MS) {
    if (display.displayOff()) {
      displayAwake = false;
    } else {
      displayConnected = false;
      displayAwake = true;
      Serial.println("Display lost (blank failed) - continuing without display");
    }
  }

  // Display: after 1 s show the level as a bar scale (while running)
  if (displayConnected && displayAwake && showDutyCycle && (millis() - lastModeChangeTime > 1000)) {
    showLevelBar(targetLevel);
    showDutyCycle = false;
  }

  // Voltage readback
  unsigned long now = millis();
  if (now - lastVoltageTime >= VOLTAGE_PERIOD_MS) {
    lastVoltageTime = now;
    readVoltage();
  }

}
