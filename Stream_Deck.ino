float version = 0.11;
// =====================================
// BUTTONS B1-D5
// =====================================

const byte buttonPins[15] = {
  53, 52, 51, 50, 49,
  48, 47, 46, 45, 44,
  43, 42, 41, 40, 39
};

const char* buttonNames[15] = {
  "B1", "B2", "B3", "B4", "B5",
  "C1", "C2", "C3", "C4", "C5",
  "D1", "D2", "D3", "D4", "D5"
};

bool lastButtonState[15];


// =====================================
// ROTARY ENCODER A1-A5
// =====================================

const byte encoderPins[5][2] = {
  {38, 37}, // A1 D1, D2
  {36, 35}, // A2 D1, D2
  {34, 33}, // A3 D1, D2
  {32, 31}, // A4 D1, D2
  {30, 29}  // A5 D1, D2
};

const char* encoderNames[5] = {
  "A1", "A2", "A3", "A4", "A5"
};

byte lastEncoderState[5];


// =====================================
// SETUP
// =====================================

void setup() {
  Serial.begin(115200);

  // Buttons
  for (byte i = 0; i < 15; i++) {
    pinMode(buttonPins[i], INPUT_PULLUP);
    lastButtonState[i] = HIGH;
  }

  // Encoder
  for (byte i = 0; i < 5; i++) {
    pinMode(encoderPins[i][0], INPUT_PULLUP);
    pinMode(encoderPins[i][1], INPUT_PULLUP);

    lastEncoderState[i] =
      (digitalRead(encoderPins[i][0]) << 1) |
       digitalRead(encoderPins[i][1]);
  }
  Serial.print("Version: ");
  Serial.println(version);
  Serial.print("Layout: ");
  Serial.println("A1 (RE), A2 (RE), A3 (RE), A4 (RE), A5 (RE), B1 (B), B2 (B), B3 (B), B4 (B), B5 (B), C1 (B), C2 (B), C3 (B), C4 (B), C5 (B), D1 (B), D2 (B), D3 (B), D4 (B), D5 (B)");

}


// =====================================
// LOOP
// =====================================

void loop() {

  // -----------------------------------
  // BUTTONS ABFRAGEN
  // -----------------------------------

  for (byte i = 0; i < 15; i++) {
    bool currentState = digitalRead(buttonPins[i]);

    if (lastButtonState[i] == HIGH &&
        currentState == LOW) {

      Serial.println(buttonNames[i]);
    }

    lastButtonState[i] = currentState;
  }


  // -----------------------------------
  // ROTARY ENCODER ABFRAGEN
  // -----------------------------------

  for (byte i = 0; i < 5; i++) {

    byte currentState =
      (digitalRead(encoderPins[i][0]) << 1) |
       digitalRead(encoderPins[i][1]);

    if (currentState != lastEncoderState[i]) {

      // Rechts
      if (
        (lastEncoderState[i] == 0b00 && currentState == 0b01) ||
        (lastEncoderState[i] == 0b01 && currentState == 0b11) ||
        (lastEncoderState[i] == 0b11 && currentState == 0b10) ||
        (lastEncoderState[i] == 0b10 && currentState == 0b00)
      ) {
        Serial.print(encoderNames[i]);
        Serial.println(" r");
      }

      // Links
      else if (
        (lastEncoderState[i] == 0b00 && currentState == 0b10) ||
        (lastEncoderState[i] == 0b10 && currentState == 0b11) ||
        (lastEncoderState[i] == 0b11 && currentState == 0b01) ||
        (lastEncoderState[i] == 0b01 && currentState == 0b00)
      ) {
        Serial.print(encoderNames[i]);
        Serial.println(" l");
      }

      lastEncoderState[i] = currentState;
    }
  }
}
