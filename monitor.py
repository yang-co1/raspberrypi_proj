"""도마뱀 사육장 온도·습도 모니터.

라즈베리파이 + HW-220(HTU21D, I2C) 센서로 주기적으로 측정하고, 범위를 벗어나면 경고를 출력하고,
모든 측정값을 log.csv에 기록한다.

실행:   python3 monitor.py
자체검사: python3 monitor.py --test   (센서 없이 PC에서도 동작)
"""
import csv
import sys
import time
from datetime import datetime
from pathlib import Path

# 크레스티드 게코 기준. 28°C 이상이 오래가면 열 스트레스 위험.
TEMP_MIN, TEMP_MAX = 18.0, 27.0   # °C (밤 18~22, 낮 22~26이 적정)
HUM_MIN, HUM_MAX = 50.0, 85.0     # % (분무 직후 80% 안팎, 낮에는 50~60%까지 마름)
INTERVAL_SEC = 60
READ_TIMEOUT_SEC = 5
LOG_FILE = Path(__file__).with_name("log.csv")
ALERT_REPEAT_MIN = 30    # 고온이 계속되면 이 간격(분)으로 다시 알림
RECOVER_MARGIN = 0.5     # 27.0을 넘으면 고온, 26.5 이하로 내려와야 복구 (경계에서 알림 폭탄 방지)


def check(temp, hum):
    """범위를 벗어난 항목의 경고 메시지 목록을 돌려준다. 정상이면 빈 목록."""
    alerts = []
    if temp < TEMP_MIN:
        alerts.append(f"온도 낮음 {temp:.1f}°C (최소 {TEMP_MIN})")
    elif temp > TEMP_MAX:
        alerts.append(f"온도 높음 {temp:.1f}°C (최대 {TEMP_MAX})")
    if hum < HUM_MIN:
        alerts.append(f"습도 낮음 {hum:.1f}% (최소 {HUM_MIN})")
    elif hum > HUM_MAX:
        alerts.append(f"습도 높음 {hum:.1f}% (최대 {HUM_MAX})")
    return alerts


def decide_alert(was_hot, temp, now, last_sent):
    """고온 알림을 보낼지 정한다. (보낼 메시지 또는 None, 고온 상태, 마지막 발송 시각)을 돌려준다."""
    if not was_hot:
        if temp > TEMP_MAX:
            return f"🔥 온도 높음 {temp:.1f}°C (최대 {TEMP_MAX})", True, now
        return None, False, last_sent
    if temp <= TEMP_MAX - RECOVER_MARGIN:
        return f"✅ 온도 정상 복구 {temp:.1f}°C", False, now
    if now - last_sent >= ALERT_REPEAT_MIN * 60:
        return f"🔥 아직 높음 {temp:.1f}°C (최대 {TEMP_MAX})", True, now
    return None, True, last_sent


def log(temp, hum, alerts):
    is_new = not LOG_FILE.exists()
    with LOG_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["time", "temp_c", "humidity", "alerts"])
        w.writerow([datetime.now().isoformat(timespec="seconds"),
                    f"{temp:.1f}", f"{hum:.1f}", " / ".join(alerts)])


class SensorTimeout(Exception):
    """센서 무응답. OSError 계열이면 라이브러리의 `except OSError: pass`에 삼켜지므로 Exception을 직접 상속."""


def _timeout(signum, frame):
    raise SensorTimeout("센서 응답 없음")


def main():
    import signal

    import board
    from adafruit_htu21d import HTU21D

    try:
        sensor = HTU21D(board.I2C())  # I2C 주소 0x40
    except (ValueError, OSError) as e:
        sys.exit(f"센서를 찾지 못함: {e}\n배선과 `sudo i2cdetect -y 1` 결과에 40이 있는지 확인하세요.")

    # 라이브러리는 센서가 빠지면 읽기 안에서 무한 대기한다. 5초 넘으면 끊는다.
    signal.signal(signal.SIGALRM, _timeout)
    print(f"모니터 시작: 온도 {TEMP_MIN}~{TEMP_MAX}°C, 습도 {HUM_MIN}~{HUM_MAX}%")
    try:
        while True:
            signal.alarm(READ_TIMEOUT_SEC)
            try:
                temp, hum = sensor.temperature, sensor.relative_humidity
                signal.alarm(0)  # try 안에서 끄므로, 끄기 직전에 울려도 아래 except가 잡는다
            except (OSError, RuntimeError, ValueError, SensorTimeout) as e:
                signal.alarm(0)  # 대기 중에 알람이 울려 except 밖으로 새지 않게 먼저 끈다
                # ValueError = CRC 불일치(통신 잡음), SensorTimeout = 센서 무응답
                print(f"⚠ 센서 읽기 실패, 재시도: {e}")
                time.sleep(2)
                continue
            hum = min(max(hum, 0.0), 100.0)  # 라이브러리가 범위 밖 값을 그대로 돌려줄 수 있음
            alerts = check(temp, hum)
            try:
                log(temp, hum, alerts)
            except OSError as e:
                # 기록이 안 돼도 감시와 경고는 계속한다.
                print(f"⚠ log.csv 기록 실패: {e}")
            status = "⚠ " + " / ".join(alerts) if alerts else "정상"
            print(f"{datetime.now():%H:%M:%S}  {temp:.1f}°C  {hum:.1f}%  {status}")
            time.sleep(INTERVAL_SEC)
    except KeyboardInterrupt:
        print("종료")


def self_test():
    assert check(24, 65) == []
    assert check(16, 65) == [f"온도 낮음 16.0°C (최소 {TEMP_MIN})"]
    assert len(check(29, 40)) == 2

    import tempfile
    global LOG_FILE
    with tempfile.TemporaryDirectory() as d:
        LOG_FILE = Path(d) / "log.csv"
        log(24.0, 65.0, [])
        log(29.0, 40.0, check(29, 40))
        with LOG_FILE.open(encoding="utf-8") as f:
            rows = list(csv.reader(f))
    assert rows[0] == ["time", "temp_c", "humidity", "alerts"]
    assert rows[1][1:] == ["24.0", "65.0", ""] and "온도 높음" in rows[2][3]
    assert not issubclass(SensorTimeout, OSError)  # 라이브러리에 삼켜지지 않아야 함

    # 텔레그램 고온 알림: (메시지, 고온 상태, 마지막 발송 시각)
    repeat = ALERT_REPEAT_MIN * 60
    assert decide_alert(False, 25.0, 0, None) == (None, False, None)        # 정상이면 조용
    assert decide_alert(False, TEMP_MAX, 0, None)[0] is None                # 경계값 27.0은 정상
    msg, hot, sent = decide_alert(False, 28.3, 100, None)                   # 고온 진입 → 즉시 알림
    assert msg.startswith("🔥 온도 높음 28.3°C") and hot and sent == 100
    assert decide_alert(True, 28.5, 160, 100) == (None, True, 100)          # 1분 뒤엔 중복 안 보냄
    msg, hot, sent = decide_alert(True, 28.5, 100 + repeat, 100)            # 30분 지나면 재알림
    assert msg.startswith("🔥 아직 높음 28.5°C") and hot and sent == 100 + repeat
    assert decide_alert(True, 26.8, 200, 100) == (None, True, 100)          # 26.5~27 사이: 아직 복구 아님
    msg, hot, _ = decide_alert(True, TEMP_MAX - RECOVER_MARGIN, 200, 100)   # 26.5 이하 → 복구 알림
    assert msg.startswith("✅ 온도 정상 복구 26.5°C") and not hot
    print("자체검사 통과")


if __name__ == "__main__":
    self_test() if "--test" in sys.argv else main()
