#include <Arduino.h>

const byte firstPin = 22, led = 13;
bool active[16];
unsigned long lastValid;
char line[32];
byte used;
bool invalid;

void relay(byte i, bool on) {
  digitalWrite(firstPin + i, on ? LOW : HIGH);
  active[i] = on;
}

void allOff() {
  for (byte i = 0; i < 16; ++i) relay(i, false);
  digitalWrite(led, LOW);
}

void setup() {
  for (byte i = 0; i < 16; ++i) digitalWrite(firstPin + i, HIGH);
  for (byte i = 0; i < 16; ++i) pinMode(firstPin + i, OUTPUT);
  pinMode(led, OUTPUT);
  allOff();
  Serial.begin(115200);
  lastValid = millis();
}

bool execute() {
  if (!strcmp(line, "ID?")) Serial.println(F("MATRIX,1,1.0.0"));
  else if (!strcmp(line, "PING")) Serial.println(F("PONG"));
  else if (!strcmp(line, "STATE?")) {
    for (bool on : active) Serial.write(on ? '1' : '0');
    Serial.println();
  } else {
    if (!strcmp(line, "ALLOFF")) allOff();
    else if (used == 6 && !strncmp(line, "SLOT ", 5) && line[5] >= '0' && line[5] <= '6') {
      byte slot = line[5] - '0';
      for (byte i = 4; i < 16; ++i) relay(i, false);
      if (slot) {
        relay(2 * slot + 2, true);
        relay(2 * slot + 3, true);
      }
    } else if ((used == 7 || used == 8) && !strncmp(line, "SET ", 4)
               && line[used-2] == ' ' && (line[used-1] == '0' || line[used-1] == '1')
               && isDigit(line[4]) && (used == 7 || (line[4] == '1' && isDigit(line[5])))) {
      int n = atoi(line + 4);
      if (n < 1 || n > 16) return false;
      byte i = n - 1;
      bool on = line[used-1] == '1';
      if (on && i < 4 && active[i ^ 1]) return false;
      if (on && i >= 4) {
        for (byte j = 4; j < 16; ++j)
          if (active[j] && i / 2 != j / 2) return false;
      }
      relay(i, on);
    } else return false;
    Serial.println(F("OK"));
  }
  return true;
}

void loop() {
  if (millis() - lastValid > 5000UL) {
    allOff();
    lastValid = millis();
  }
  if (!Serial.available()) return;
  char c = Serial.read();
  if (c == '\n') {
    if (used && line[used-1] == '\r') --used;
    line[used] = 0;
    if (!invalid && execute()) {
      lastValid = millis();
      digitalWrite(led, HIGH);
    } else Serial.println(F("ERR invalid command or interlock"));
    used = 0;
    invalid = false;
  } else if (!c || used >= sizeof(line)-1) invalid = true;
  else line[used++] = c;
}
