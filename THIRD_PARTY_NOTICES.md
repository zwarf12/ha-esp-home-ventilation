# Third-party notices

## Project

`ha-esp-home-ventilation` is licensed under **GPL-3.0-or-later**.
Copyright (C) 2026 zwarf12. The canonical project license is
[`LICENSE`](LICENSE), and the canonical license text is available at
<https://www.gnu.org/licenses/gpl-3.0.html>.

## Firmware and build components

The following upstream components retain their own licenses and notices. No
upstream copyright holder is asserted here.

| Component | Role in this project | Upstream source | License and canonical license link |
| --- | --- | --- | --- |
| MQTT 2.6.0 (256dpi arduino-mqtt wrapper) | ESP8266 MQTT client used for commands, retained state, discovery, and LWT availability. | <https://github.com/256dpi/arduino-mqtt> | MIT — <https://github.com/256dpi/arduino-mqtt/blob/master/LICENSE.md> |
| SparkFun Qwiic Alphanumeric Display Arduino Library 2.2.11 | HT16K33 alphanumeric display support. | <https://github.com/sparkfun/SparkFun_Alphanumeric_Display_Arduino_Library> | MIT for code — <https://github.com/sparkfun/SparkFun_Alphanumeric_Display_Arduino_Library/blob/HEAD/LICENSE.md> |
| ESP8266 Arduino core 3.1.2, including ArduinoOTA | ESP8266 board support, networking, and ArduinoOTA update support. | <https://github.com/esp8266/Arduino> | LGPL-2.1 — <https://github.com/esp8266/Arduino/blob/master/LICENSE> |
| ArduinoCLI 1.6.0 | Build and compile tool only; not linked into the firmware or Home Assistant integration. | <https://github.com/arduino/arduino-cli> | GPL-3.0 — <https://github.com/arduino/arduino-cli/blob/master/LICENSE.txt> |

Refer to each upstream repository for its complete copyright and license
notices, dependencies, and any additional terms.
