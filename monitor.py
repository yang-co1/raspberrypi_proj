"""도마뱀 사육장 온도·습도 모니터.

라즈베리파이 + HW-220(HTU21D, I2C) 센서로 주기적으로 측정하고, 범위를 벗어나면 경고를 출력하고,
모든 측정값을 log.csv에 기록한다. 고온이거나 센서가 오래 응답하지 않으면
텔레그램으로 알린다 (환경변수 TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID가 있을 때만).

실행:   python3 monitor.py
자체검사: python3 monitor.py --test   (센서 없이 PC에서도 동작)
"""
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib import error, parse, request

# 크레스티드 게코 기준. 28°C 이상이 오래가면 열 스트레스 위험.
TEMP_MIN, TEMP_MAX = 18.0, 27.0   # °C (밤 18~22, 낮 22~26이 적정)
HUM_MIN, HUM_MAX = 50.0, 85.0     # % (분무 직후 80% 안팎, 낮에는 50~60%까지 마름)
INTERVAL_SEC = 60
READ_TIMEOUT_SEC = 5
LOG_FILE = Path(__file__).with_name("log.csv")
ALERT_REPEAT_MIN = 30    # 고온이 계속되면 이 간격(분)으로 다시 알림
RECOVER_MARGIN = 0.5     # 27.0을 넘으면 고온, 26.5 이하로 내려와야 복구 (경계에서 알림 폭탄 방지)
SENSOR_DOWN_MIN = 5      # 센서가 이 시간(분) 넘게 응답하지 않으면 알림
TELEGRAM_TIMEOUT_SEC = 10  # 연결·응답 단계마다 기다리는 시간
TELEGRAM_TOTAL_SEC = 30    # 전송 한 번에 쓰는 최대 시간 (DNS 지연 등으로 측정이 밀리지 않게)
# \d는 아라비아 숫자 같은 비ASCII 숫자도 받으므로 [0-9]를 쓴다.
TOKEN_RE = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")       # BotFather 토큰 형식
CHAT_ID_RE = re.compile(r"-?[0-9]+|@[A-Za-z0-9_]+")   # 숫자 id 또는 @채널이름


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
    if temp > TEMP_MAX and now - last_sent >= ALERT_REPEAT_MIN * 60:
        return f"🔥 아직 높음 {temp:.1f}°C (최대 {TEMP_MAX})", True, now
    return None, True, last_sent


def decide_sensor_alert(alerted, read_ok, now, last_ok):
    """센서 무응답 알림을 보낼지 정한다. (보낼 메시지 또는 None, 알림 보낸 상태)를 돌려준다."""
    if read_ok:
        return ("✅ 센서 다시 응답", False) if alerted else (None, False)
    if not alerted and now - last_ok >= SENSOR_DOWN_MIN * 60:
        return f"⚠ 센서 응답 없음 ({SENSOR_DOWN_MIN}분 넘게). 배선을 확인하세요.", True
    return None, alerted


def telegram_config(env):
    """환경변수에서 (토큰, chat id)를 읽는다. 없거나 형식이 틀리면 None과 이유를 돌려준다."""
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return None, "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 환경변수가 없음"
    # 형식 검사: 이상한 문자가 섞이면 urllib 오류 메시지에 토큰이 담긴 URL이 찍힐 수 있다.
    if not TOKEN_RE.fullmatch(token):
        return None, "TELEGRAM_BOT_TOKEN 형식이 틀림 (예: 123456:ABC-def)"
    if not CHAT_ID_RE.fullmatch(chat_id):
        return None, "TELEGRAM_CHAT_ID 형식이 틀림 (숫자 또는 @채널이름)"
    return (token, chat_id), None


def send_telegram(text, config):
    """텔레그램으로 메시지를 보낸다. 성공하면 True. 실패 이유는 출력하되 토큰은 절대 출력하지 않는다."""
    token, chat_id = config
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    try:
        with request.urlopen(url, data=data, timeout=TELEGRAM_TIMEOUT_SEC) as resp:
            body = json.load(resp)
        if isinstance(body, dict) and body.get("ok") is True:
            return True
        print(f"⚠ 텔레그램 전송 실패: {_description(body) or '응답이 ok가 아님'}")
    except error.HTTPError as e:
        # 401 = 토큰 틀림, 400 "chat not found" = chat id 틀림. 응답 설명에는 토큰이 없다.
        try:
            reason = _description(json.load(e))
        except Exception:  # noqa: BLE001 - 오류 응답 본문이 깨져도 이유만 비우고 넘어간다
            reason = ""
        print(f"⚠ 텔레그램 전송 실패: HTTP {e.code} {reason}")
    except error.URLError as e:
        print(f"⚠ 텔레그램 전송 실패 (네트워크): {e.reason}")
    except Exception as e:  # noqa: BLE001 - 아래 주석 참고, 실패는 출력함
        # 알림 실패가 감시를 멈추면 안 된다. str(e)에는 토큰이 담긴 URL이 들어갈 수 있어 이름만 출력.
        print(f"⚠ 텔레그램 전송 실패: {type(e).__name__}")
    return False


def _description(body):
    return str(body.get("description", "")) if isinstance(body, dict) else ""


def log(temp, hum, alerts):
    is_new = not LOG_FILE.exists()
    with LOG_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["time", "temp_c", "humidity", "alerts"])
        w.writerow([datetime.now().isoformat(timespec="seconds"),
                    f"{temp:.1f}", f"{hum:.1f}", " / ".join(alerts)])


class AlarmTimeout(Exception):
    """SIGALRM 시간 초과. OSError 계열이면 센서 라이브러리의 `except OSError: pass`에 삼켜지므로 Exception을 직접 상속."""


def _timeout(signum, frame):
    raise AlarmTimeout("응답 시간 초과")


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

    tg, why = telegram_config(os.environ)

    def notify(msg):
        """메시지가 없거나, 텔레그램이 꺼져 있거나, 전송에 성공하면 True."""
        if msg is None or tg is None:
            return True
        signal.alarm(TELEGRAM_TOTAL_SEC)
        try:
            ok = send_telegram(msg, tg)  # 알람이 안에서 울리면 send_telegram이 실패로 처리
            signal.alarm(0)
            return ok
        except AlarmTimeout:  # 전송이 끝난 직후 알람이 울린 경우
            signal.alarm(0)
            print("⚠ 텔레그램 전송 시간 초과")
            return False

    if tg is None:
        print(f"⚠ 텔레그램 알림 꺼짐: {why}")
    elif notify(f"🦎 모니터 시작 (고온 기준 {TEMP_MAX}°C 초과)"):
        print("텔레그램 연결 확인")
    else:
        print("⚠ 텔레그램 시작 메시지 전송 실패. 감시는 계속하고, 알림은 다음 측정 때 다시 시도한다.")

    was_hot, last_sent = False, None
    sensor_alerted, last_ok = False, time.monotonic()
    try:
        while True:
            signal.alarm(READ_TIMEOUT_SEC)
            try:
                temp, hum = sensor.temperature, sensor.relative_humidity
                signal.alarm(0)  # try 안에서 끄므로, 끄기 직전에 울려도 아래 except가 잡는다
            except (OSError, RuntimeError, ValueError, AlarmTimeout) as e:
                signal.alarm(0)  # 대기 중에 알람이 울려 except 밖으로 새지 않게 먼저 끈다
                # ValueError = CRC 불일치(통신 잡음), AlarmTimeout = 센서 무응답
                print(f"⚠ 센서 읽기 실패, 재시도: {e}")
                msg, alerted = decide_sensor_alert(sensor_alerted, False, time.monotonic(), last_ok)
                if notify(msg):
                    sensor_alerted = alerted
                time.sleep(2)
                continue
            last_ok = time.monotonic()
            msg, alerted = decide_sensor_alert(sensor_alerted, True, last_ok, last_ok)
            if notify(msg):
                sensor_alerted = alerted

            hum = min(max(hum, 0.0), 100.0)  # 라이브러리가 범위 밖 값을 그대로 돌려줄 수 있음
            alerts = check(temp, hum)
            try:
                log(temp, hum, alerts)  # 전송이 느려져도 기록은 먼저 남긴다
            except OSError as e:
                # 기록이 안 돼도 감시와 경고는 계속한다.
                print(f"⚠ log.csv 기록 실패: {e}")
            msg, now_hot, sent_at = decide_alert(was_hot, temp, time.monotonic(), last_sent)
            # 전송에 실패하면 상태를 그대로 둬서 다음 측정 때 다시 보낸다.
            if notify(msg):
                was_hot, last_sent = now_hot, sent_at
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
    assert not issubclass(AlarmTimeout, OSError)  # 라이브러리에 삼켜지지 않아야 함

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
    assert decide_alert(True, 26.8, 100 + repeat, 100) == (None, True, 100)  # 그 구간에선 "아직 높음"도 안 보냄
    msg, hot, _ = decide_alert(True, TEMP_MAX - RECOVER_MARGIN, 200, 100)   # 26.5 이하 → 복구 알림
    assert msg.startswith("✅ 온도 정상 복구 26.5°C") and not hot

    # 텔레그램 설정 검증: 없거나 형식이 틀리면 꺼짐, 이유에 토큰 값은 안 들어감
    good = {"TELEGRAM_BOT_TOKEN": "123456:ABC-def_9", "TELEGRAM_CHAT_ID": "987654"}
    assert telegram_config(good) == (("123456:ABC-def_9", "987654"), None)
    assert telegram_config({**good, "TELEGRAM_CHAT_ID": "-100123"})[0] is not None  # 그룹 id
    assert telegram_config({})[0] is None
    bad, why = telegram_config({**good, "TELEGRAM_BOT_TOKEN": "123456:SECRETX yz\n"})
    assert bad is None and "SECRETX" not in why
    assert telegram_config({**good, "TELEGRAM_CHAT_ID": "12; rm"})[0] is None
    assert telegram_config({**good, "TELEGRAM_BOT_TOKEN": "١٢٣:AAH"})[0] is None  # 아라비아 숫자 등 비ASCII 거부

    # 센서 무응답 알림: (메시지, 알림 보낸 상태)
    down = SENSOR_DOWN_MIN * 60
    assert decide_sensor_alert(False, True, 1000, 0) == (None, False)
    assert decide_sensor_alert(False, False, down - 1, 0) == (None, False)  # 잠깐 끊긴 건 조용
    msg, alerted = decide_sensor_alert(False, False, down, 0)
    assert msg.startswith("⚠ 센서 응답 없음") and alerted
    assert decide_sensor_alert(True, False, down * 3, 0) == (None, True)   # 한 번만 보냄
    msg, alerted = decide_sensor_alert(True, True, down * 3, 0)
    assert msg.startswith("✅ 센서 다시 응답") and not alerted

    # 텔레그램 전송 실패는 어떤 형태든 False로 끝나고, 출력에 토큰이 없어야 한다
    import http.client
    import io
    from contextlib import redirect_stdout

    class Resp(io.BytesIO):
        pass

    class BrokenBody(io.BytesIO):
        def read(self, *a):
            raise http.client.IncompleteRead(b"")

    def http_err(body):
        return error.HTTPError("https://x/botSECRETTOKEN/", 500, "err", {}, body)

    cases = [
        (http.client.IncompleteRead(b""), False),
        (http.client.BadStatusLine("x"), False),
        (ConnectionResetError(), False),
        (error.URLError("down"), False),
        (AlarmTimeout(), False),
        (http_err(io.BytesIO(b"[1]")), False),
        (http_err(BrokenBody()), False),
        (Resp(b"[1]"), False),
        (Resp(b'{"ok": false, "description": "Bad Request"}'), False),
        (Resp(b'{"ok": true}'), True),
    ]
    real_urlopen = request.urlopen
    try:
        for outcome, expected in cases:
            def fake(*a, outcome=outcome, **k):
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            request.urlopen = fake
            out = io.StringIO()
            with redirect_stdout(out):
                assert send_telegram("t", ("1:SECRETTOKEN", "1")) is expected, outcome
            assert "SECRETTOKEN" not in out.getvalue()
            assert expected or out.getvalue(), f"실패가 조용함: {outcome!r}"
    finally:
        request.urlopen = real_urlopen
    print("자체검사 통과")


if __name__ == "__main__":
    self_test() if "--test" in sys.argv else main()
