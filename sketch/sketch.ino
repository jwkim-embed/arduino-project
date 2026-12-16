#include <Arduino.h>
#include <Arduino_RouterBridge.h>

constexpr int PIN_BUTTON = 2;
constexpr int PIN_JOY_X  = A0;   // 주의: A0은 3.3V까지만 허용. 조이스틱 VCC는 3.3V에 연결
constexpr int PIN_PIEZO  = 9;

constexpr bool INVERT_X  = false;

// 조이스틱을 한 번 밀면 한 칸 이동, 중앙으로 돌아와야 다음 칸 이동 가능
constexpr int JOY_STEP_ENTER = 280;  // 너무 민감하면 320~360으로 올리기
constexpr int JOY_NEUTRAL    = 110;  // 중앙으로 돌아왔다고 볼 범위
constexpr unsigned long STEP_COOLDOWN_MS = 140;
constexpr unsigned long DEBOUNCE_MS = 25;

int joyCenter = 512;
uint8_t curLane = 1;          // 0: 왼쪽, 1: 가운데, 2: 오른쪽
uint8_t lastSentLane = 255;
unsigned long lastJoyMs = 0;

bool joyArmed = true;
unsigned long lastStepMs = 0;

bool buttonPressed = false;
unsigned long lastButtonChangeMs = 0;

bool secondTonePending = false;  // PERFECT 두 번째 음 예약
unsigned long secondToneAtMs = 0;

void updateLane(unsigned long now) {
  int off = analogRead(PIN_JOY_X) - joyCenter;
  if (INVERT_X) off = -off;

  if (abs(off) < JOY_NEUTRAL) {      // 중앙 복귀: 다음 이동 준비
    joyArmed = true;
    return;
  }
  if (!joyArmed || now - lastStepMs < STEP_COOLDOWN_MS) return;

  if (off > JOY_STEP_ENTER) {
    if (curLane < 2) curLane++;
  } else if (off < -JOY_STEP_ENTER) {
    if (curLane > 0) curLane--;
  } else {
    return;                          // 아직 충분히 밀지 않음
  }
  joyArmed = false;
  lastStepMs = now;
}

// 눌리는 순간 바로 true. 누를 때와 뗄 때의 채터링은 모두 무시
bool buttonJustPressed(unsigned long now) {
  bool down = (digitalRead(PIN_BUTTON) == LOW);
  if (down == buttonPressed || now - lastButtonChangeMs < DEBOUNCE_MS) return false;
  buttonPressed = down;
  lastButtonChangeMs = now;
  return down;
}

// provide_safe로 등록하므로 loop()와 같은 스레드에서 실행됨
bool rpcPlayJudgeTone(String grade) {
  secondTonePending = false;
  if (grade == "PERFECT") {          // 밝은 2연음 (C6 -> E6)
    tone(PIN_PIEZO, 1047, 70);
    secondTonePending = true;
    secondToneAtMs = millis() + 75;
  } else if (grade == "GOOD") {      // 중간 단음 (G5)
    tone(PIN_PIEZO, 784, 90);
  } else {                           // 낮은 음 (C4)
    tone(PIN_PIEZO, 262, 140);
  }
  return true;
}

void setup() {
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  pinMode(PIN_PIEZO, OUTPUT);
  analogReadResolution(10);          // 항상 0~1023으로 읽기

  // 시작할 때 조이스틱에서 손을 떼고 있어야 중앙값이 맞음
  long sum = 0;
  for (int i = 0; i < 32; i++) {
    sum += analogRead(PIN_JOY_X);
    delay(3);
  }
  joyCenter = (int)(sum / 32);

  Bridge.begin();
  Bridge.provide_safe("play_judge_tone", rpcPlayJudgeTone);
}

void loop() {
  unsigned long now = millis();

  if (now - lastJoyMs >= 10) {
    lastJoyMs = now;
    updateLane(now);
    if (curLane != lastSentLane) {
      lastSentLane = curLane;
      Bridge.notify("on_lane", (int)curLane);
    }
  }

  if (buttonJustPressed(now)) {
    Bridge.notify("on_hit", (int)curLane, (long)now);
  }

  if (secondTonePending && (long)(now - secondToneAtMs) >= 0) {
    secondTonePending = false;
    tone(PIN_PIEZO, 1319, 110);
  }

  delay(1);
}