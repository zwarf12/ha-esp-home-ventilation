# Wiring and calibration

## Safety first

Disconnect power before changing wiring. Keep the controller in **OFF** during
bring-up, and verify output polarity with the fans disconnected before applying
power. **Software OFF does not cover reset, boot, or flashing:** the GPIO15/D8
boot pull-down can present the active-LOW fan-ON level before `setup()` drives
D8 HIGH and sets PWM to zero. Physically disconnect the fans or switch off their
power during every reset/boot/flashing interval; reconnect or re-enable them
only after D8 HIGH and zero PWM have been verified. The NodeMCU, controller
board, display, and 12 V system must share a common ground. Do not use this
document as a substitute for the controller board's electrical ratings or local
electrical safety requirements.

## Verified NodeMCU V2 pin map

| Signal | NodeMCU pin | ESP8266 GPIO | Firmware behavior / caution |
| --- | --- | --- | --- |
| Fan speed PWM | D5 | GPIO14 | `PIN_PWM`; 40 kHz, 8-bit duty range 0-255. |
| A_ON and B_ON | D8 | GPIO15 | `PIN_ON`; tie A_ON and B_ON together. **Active LOW**: LOW = fans on, HIGH = fans off. The boot pull-down can assert fan ON during reset/boot/flashing before `setup()` drives HIGH; isolate the fans. Boot-strap pin: must read LOW at reset for normal boot from flash; verify the controller board does not pull D8 HIGH during reset. |
| Side A direction | D3 | GPIO0 | `PIN_A_DIR`; LOW = side A inwards, HIGH = side A outwards. Boot-strap pin: it must read HIGH at reset. |
| Side B direction | D0 | GPIO16 | `PIN_B_DIR`; plain digital output, opposite to side A for the selected orientation. |
| Analog voltage feedback | A0 | A0 | `PIN_V_FB`; divided supply feedback. **Never exceed 3.3 V at A0.** |
| Display I2C SDA | D2 | GPIO4 | `PIN_SDA` for the HT16K33 display. |
| Display I2C SCL | D1 | GPIO5 | `PIN_SCL` for the HT16K33 display. |
| Mode button | D4 | GPIO2 | `PIN_BUTTON`; `INPUT_PULLUP`, LOW = pressed. |
| Rotary encoder signal 1 | D6 | GPIO12 | `PIN_ROTARY_1`; `INPUT_PULLUP`. |
| Rotary encoder signal 2 | D7 | GPIO13 | `PIN_ROTARY_2`; `INPUT_PULLUP`. |
| Ground | GND | — | Common ground with the 12 V system and controller board. |

Compact reference: PWM D5/GPIO14; tied A_ON/B_ON D8/GPIO15; A_DIR D3/GPIO0;
B_DIR D0/GPIO16; V_FB=A0; SDA D2/GPIO4; SCL D1/GPIO5; button D4/GPIO2;
rotary D6/GPIO12 and D7/GPIO13.

D3/GPIO0 is a boot-strapping pin. Check the reset-level requirement and the
controller board's direction-input behavior before relying on it; do not add a
load that prevents the required HIGH level at reset.

## Fan controller and four-fan arrangement

The firmware supports four fans: two on side A and two on side B. A_ON and B_ON
are driven identically from the tied D8 signal, while the two direction signals
select airflow orientation. In VENT mode both sides run and the firmware
switches sides every 90 seconds. In COOL mode the orientation remains fixed at
`A_IN` or `B_IN` until changed. Direction changes include a short power-off gap
and a soft start; do not bypass those controller requirements with external
wiring.

Confirm that the controller's ON input really is active LOW and that its
direction inputs match the table. A contradictory board can energize fans at
boot or run them in the wrong direction even when the software is correct.

## Display, button, and rotary encoder

Connect the HT16K33 display's I2C SDA to D2/GPIO4 and SCL to D1/GPIO5, with a
common ground and a supply suitable for the display module. The firmware
continues without a display if no display is detected. The mode button connects
D4/GPIO2 to ground when pressed, using the internal pull-up. Connect the rotary
encoder's two signal contacts to D6/GPIO12 and D7/GPIO13 and its common contact
to ground; the firmware uses internal pull-ups.

The button cycles OFF → VENT → COOL → OFF. The rotary changes levels only while
the fans are running. The display shows mode text briefly and then a level bar;
it blanks after local inactivity as described in the troubleshooting guide.

## Analog feedback and the A0 divider

A0 measures the divided fan-supply voltage. **A0 must never exceed 3.3 V**,
including supply tolerance, transients, and resistor tolerance. Design a
suitable divider from the 12 V supply with substantial margin, for example by
checking:

```text
V(A0) = V(supply) × R(lower) / (R(upper) + R(lower))
```

Choose resistor values and a wiring layout appropriate for the supply and
controller, and verify the actual pin voltage with a trusted meter before
connecting A0. Do not connect the raw 12 V supply to A0.

## Calibration

The sketch defines `FAN_PWM_FULL=80`: duty 80 out of 255 represents the
controller's 100 % speed target. Adjust this constant only for a controller
whose validated full-speed duty differs, and recheck every level afterward.
The sketch's default voltage scale is:

```text
VOLTAGE_PER_COUNT = (12.0f / 1023.0f)
```

For bring-up, measure the ADC reading while the supply is actually 12 V and use
the formula `12.0f / <ADC reading at 12 V>` for `VOLTAGE_PER_COUNT`. Perform
**per-unit** calibration with a trusted meter: compare the reported voltage
with the meter at a safe operating point, adjust the scale for that controller,
and record the result in the maintainer's private build records rather than in
public examples. Re-calibrate after changing the divider or controller.

## OFF-first bring-up checklist

1. With power removed, verify common ground, the A0 divider, D8 active-LOW
   polarity, and the controller's reset bias and safe state. D8/GPIO15 must read
   LOW at reset for normal boot from flash; verify that the controller board
   does not pull D8 HIGH during reset, because that can prevent normal boot.
   Also verify the D3/GPIO0 boot-strap requirement. Keep the fans physically
   disconnected or their power switched off.
2. During every reset, boot, and flash, keep the fans isolated. After `setup()`
   has run, confirm that D8 is HIGH, PWM duty is zero, and all fans are stopped
   before reconnecting or re-enabling them; repeat this safe-state validation
   after each reset.
3. Test direction outputs and orientation in a safe, low-speed setup; verify
   that A_IN/B_IN produce the intended airflow and that direction changes have
   a power-off gap.
4. Test levels 1-4 (60/80/90/100 percent targets), soft start, and VENT side
   switching. Confirm that `FAN_PWM_FULL` is appropriate for the controller.
5. Verify voltage readback against a trusted meter and calibrate
   `VOLTAGE_PER_COUNT` per unit. The sketch declares `FAULT_VOLTAGE 8.0f` and
   raises a fault when a running mode reports less than 8.0 V; confirm that
   this threshold and the divider are suitable for the installation.
6. Only after all checks pass, test MQTT commands, local controls, display
   behavior, and OTA with the fans OFF.
