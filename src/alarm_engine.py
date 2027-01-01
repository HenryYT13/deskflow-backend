"""
DeskFlow - Centralized Alarm Engine
Manages alarm state, monotonic epochs, UUIDv4 session tracking,
anti-brute-force rate limiting, and synchronized MQTT publishing.
"""

import time
import json
import uuid
import asyncio
import logging
import paho.mqtt.client as mqtt
from dataclasses import dataclass, asdict
from typing import Optional, Dict, Any, List

logger = logging.getLogger("DeskFlow.AlarmEngine")


class AlarmPublishError(Exception):
    def __init__(self, message: str, rc: Optional[int] = None):
        super().__init__(message)
        self.rc = rc


@dataclass
class AlarmSession:
    session_id: str
    epoch: int
    question: str
    solution: int
    created_at: float
    failed_attempts: int = 0
    cooldown_until: float = 0.0
    is_locked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "epoch": self.epoch,
            "question": self.question,
            "solution": self.solution,
            "created_at": self.created_at,
            "failed_attempts": self.failed_attempts,
            "cooldown_until": self.cooldown_until,
            "is_locked": self.is_locked,
        }

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "active": True,
            "session_id": self.session_id,
            "epoch": self.epoch,
            "question": self.question,
            "created_at": self.created_at,
            "failed_attempts": self.failed_attempts,
            "cooldown_until": self.cooldown_until,
            "is_locked": self.is_locked,
        }


class AlarmEngine:
    def __init__(self, mqtt_client: Optional[mqtt.Client] = None):
        self.mqtt_client = mqtt_client
        self._lock = asyncio.Lock()
        self._alarm_epoch: int = 0
        self._active_session: Optional[AlarmSession] = None
        # Anti-oversleep (Wake-up verification) state (#102 level 1/2)
        self.anti_oversleep_enabled: bool = True
        self.anti_oversleep_delay_sec: int = 300
        self.anti_oversleep_level: int = 1  # 1 = 1-tap button, 2 = captcha/keyword challenge
        self._wakeup_state: str = "idle"  # idle | waiting | prompt
        self._wakeup_check_at: float = 0.0
        self._wakeup_deadline: float = 0.0
        self._wakeup_question: str = ""
        self._wakeup_solution: int = 0
        self._wakeup_captcha: str = ""
        self._notify_hook = None

    def set_notify_hook(self, hook) -> None:
        self._notify_hook = hook

    def set_anti_oversleep(self, enabled: Optional[bool] = None, delay_sec: Optional[int] = None, level: Optional[int] = None) -> None:
        if enabled is not None:
            self.anti_oversleep_enabled = bool(enabled)
        if delay_sec is not None:
            self.anti_oversleep_delay_sec = max(30, min(1800, int(delay_sec)))
        if level is not None:
            self.anti_oversleep_level = 2 if int(level) >= 2 else 1

    def _emit_notify(self, kind: str, title: str, body: str, priority: str = "high") -> None:
        if self._notify_hook:
            try:
                self._notify_hook(kind, title, body, priority)
            except Exception as e:
                logger.warning(f"[AlarmEngine] Notify hook failed: {e}")

    def set_mqtt_client(self, client: mqtt.Client) -> None:
        self.mqtt_client = client

    def _publish_alarm_mqtt(self, payload: dict) -> None:
        """
        Publishes an alarm command to MQTT with connection and return code validation.
        MUST be called while holding self._lock.
        """
        if not self.mqtt_client:
            logger.warning("[AlarmEngine] MQTT client is not configured; simulated publish.")
            return

        if not self.mqtt_client.is_connected():
            logger.error("[AlarmEngine] MQTT client is NOT connected to broker. Hardware publish dropped!")
            raise AlarmPublishError("MQTT client disconnected from broker", rc=mqtt.MQTT_ERR_NO_CONN)

        payload_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        msg_info = self.mqtt_client.publish("deskflow/alarm", payload_str, qos=1)

        if msg_info.rc != mqtt.MQTT_ERR_SUCCESS:
            err_str = mqtt.error_string(msg_info.rc)
            logger.error(f"[AlarmEngine] MQTT publish failed with rc={msg_info.rc} ({err_str})")
            raise AlarmPublishError(f"MQTT publish failed: {err_str}", rc=msg_info.rc)

        if hasattr(msg_info, "wait_for_publish"):
            try:
                msg_info.wait_for_publish(timeout=1.5)
            except (RuntimeError, ValueError) as wait_err:
                logger.warning(f"[AlarmEngine] MQTT wait_for_publish warning: {wait_err}")

        logger.info(
            f"[AlarmEngine] MQTT command '{payload.get('action')}' published "
            f"(cmd_id={payload.get('cmd_id', '-')}, epoch={self._alarm_epoch})."
        )

    async def get_active_session_public(self) -> Dict[str, Any]:
        async with self._lock:
            base = {
                "anti_oversleep_enabled": self.anti_oversleep_enabled,
                "anti_oversleep_delay_sec": self.anti_oversleep_delay_sec,
                "anti_oversleep_level": self.anti_oversleep_level,
                "wakeup_state": self._wakeup_state,
                "wakeup_pending": self._wakeup_state == "prompt",
                "wakeup_waiting": self._wakeup_state == "waiting",
                "wakeup_check_at": self._wakeup_check_at if self._wakeup_state != "idle" else None,
                "wakeup_deadline": self._wakeup_deadline if self._wakeup_state == "prompt" else None,
                "wakeup_captcha": self._wakeup_captcha if (self._wakeup_state == "prompt" and self.anti_oversleep_level >= 2) else "",
            }
            if not self._active_session:
                return {
                    **base,
                    "active": False,
                    "session_id": None,
                    "epoch": self._alarm_epoch,
                    "question": None,
                    "created_at": None,
                    "failed_attempts": 0,
                    "cooldown_until": 0.0,
                    "is_locked": False,
                }
            res = self._active_session.to_public_dict()
            res.update(base)
            return res

    async def trigger_alarm(self, question: str, solution: int, session_id: Optional[str] = None, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Triggers or replaces an active math alarm."""
        async with self._lock:
            sid = session_id or str(uuid.uuid4())
            cid = cmd_id or uuid.uuid4().hex[:12]
            target_epoch = self._alarm_epoch + 1

            new_session = AlarmSession(
                session_id=sid,
                epoch=target_epoch,
                question=question,
                solution=int(solution),
                created_at=time.time(),
            )

            payload = {
                "action": "math_alarm_trigger",
                "math_q": question,
                "session_id": sid,
                "epoch": target_epoch,
                "cmd_id": cid,
            }

            try:
                self._publish_alarm_mqtt(payload)
            except AlarmPublishError:
                logger.error("[AlarmEngine] Rollback trigger state due to MQTT publish failure.")
                raise

            self._alarm_epoch = target_epoch
            self._active_session = new_session
            self._wakeup_state = "idle"
            self._emit_notify(
                "alarm_ringing",
                "DeskFlow Báo thức đang reo!",
                f"Giải toán để tắt âm báo thức: {question}",
                "urgent",
            )
            logger.info(f"[AlarmEngine] Math Alarm triggered (session={sid}, epoch={target_epoch}, q='{question}')")
            return {"success": True, "session_id": sid, "epoch": target_epoch, "cmd_id": cid}

    async def solve_alarm(self, session_id: str, answer: int) -> Dict[str, Any]:
        """Validates solution and silences hardware if correct."""
        async with self._lock:
            if not self._active_session or self._active_session.session_id != session_id:
                raise ValueError("stale_session")

            sess = self._active_session
            if sess.is_locked:
                raise PermissionError("alarm_locked")
            if time.time() < sess.cooldown_until:
                raise TimeoutError("cooldown_active")

            if answer != sess.solution:
                sess.failed_attempts += 1
                if sess.failed_attempts >= 8:
                    sess.is_locked = True
                    raise PermissionError("alarm_locked")
                elif sess.failed_attempts >= 5:
                    sess.cooldown_until = time.time() + 60.0
                    raise TimeoutError("cooldown_active")
                raise ValueError("incorrect_answer")

            target_epoch = self._alarm_epoch + 1
            payload = {
                "action": "stop_alarm",
                "session_id": session_id,
                "epoch": target_epoch,
            }

            try:
                self._publish_alarm_mqtt(payload)
            except AlarmPublishError:
                logger.error("[AlarmEngine] Rollback solve state due to MQTT publish failure.")
                raise

            solved_q = sess.question
            solved_ans = sess.solution
            self._alarm_epoch = target_epoch
            self._active_session = None
            if self.anti_oversleep_enabled:
                self._wakeup_state = "waiting"
                self._wakeup_check_at = time.time() + self.anti_oversleep_delay_sec
                self._wakeup_question = solved_q
                self._wakeup_solution = solved_ans
            logger.info(f"[AlarmEngine] Math Alarm solved successfully (session={session_id}, epoch={target_epoch})")
            return {
                "success": True,
                "epoch": target_epoch,
                "wakeup_scheduled": self.anti_oversleep_enabled,
                "wakeup_check_in_sec": self.anti_oversleep_delay_sec if self.anti_oversleep_enabled else 0,
                "message": "Alarm solved and silenced.",
            }

    async def confirm_awake(self, captcha: Optional[str] = None, bypass_captcha: bool = False) -> Dict[str, Any]:
        """Confirms the user is actually awake, cancelling pending anti-oversleep re-trigger."""
        async with self._lock:
            if (
                not bypass_captcha
                and self._wakeup_state == "prompt"
                and self.anti_oversleep_level >= 2
                and self._wakeup_captcha
            ):
                if str(captcha or "").strip().upper() != self._wakeup_captcha.upper():
                    raise ValueError("wakeup_captcha_mismatch")
            was_state = self._wakeup_state
            self._wakeup_state = "idle"
            self._wakeup_check_at = 0.0
            self._wakeup_deadline = 0.0
            self._wakeup_captcha = ""
            try:
                self._publish_alarm_mqtt({"action": "wakeup_confirmed"})
            except AlarmPublishError:
                pass
            logger.info(f"[AlarmEngine] Wake-up confirmed by user (previous state={was_state}).")
            return {"success": True, "previous_state": was_state}

    async def shake_dismiss_active_alarm(self, shakes: int = 20) -> Dict[str, Any]:
        """(#103) Android accelerometer Shake 20x alarm challenge dismiss."""
        if int(shakes) < 20:
            raise ValueError("insufficient_shakes")
        async with self._lock:
            target_epoch = self._alarm_epoch + 1
            if self._active_session:
                self._publish_alarm_mqtt({"action": "stop_alarm", "session_id": self._active_session.session_id, "epoch": target_epoch, "method": "shake_20x"})
                self._alarm_epoch = target_epoch
                self._active_session = None
            else:
                self._publish_alarm_mqtt({"action": "stop_alarm", "epoch": target_epoch, "method": "shake_20x"})
                self._alarm_epoch = target_epoch
            self._wakeup_state = "idle"
            self._wakeup_captcha = ""
            return {"success": True, "method": "shake_20x", "epoch": target_epoch}

    async def check_wakeup_tick(self) -> None:
        """Periodic check (~5s) driving anti-oversleep prompt & automatic alarm re-trigger."""
        now = time.time()
        should_retrigger = False
        retrigger_q = ""
        retrigger_sol = 0

        async with self._lock:
            if self._active_session is not None or self._wakeup_state == "idle":
                return
            if self._wakeup_state == "waiting" and now >= self._wakeup_check_at:
                import secrets
                self._wakeup_state = "prompt"
                self._wakeup_deadline = now + 45.0
                if self.anti_oversleep_level >= 2:
                    self._wakeup_captcha = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))
                else:
                    self._wakeup_captcha = ""
                try:
                    self._publish_alarm_mqtt({
                        "action": "math_alarm_wakeup_check",
                        "timeout_sec": 45,
                        "level": self.anti_oversleep_level,
                        "captcha": self._wakeup_captcha,
                    })
                except AlarmPublishError:
                    pass
                msg_body = (
                    f"Nhập mã xác nhận '{self._wakeup_captcha}' trên Web/App trong 45s để chứng minh bạn đã tỉnh!"
                    if self.anti_oversleep_level >= 2 and self._wakeup_captcha
                    else "Bấm xác nhận trên ESP32, Web hoặc ĐT trong 45s nếu không báo thức sẽ reo lại!"
                )
                self._emit_notify("wakeup_check", "Bạn còn thức chứ?", msg_body, "urgent")
                logger.info(f"[AlarmEngine] Anti-oversleep L{self.anti_oversleep_level} prompt sent (45s window).")
            elif self._wakeup_state == "prompt" and now >= self._wakeup_deadline:
                import random
                a = random.randint(12, 48)
                b = random.randint(13, 47)
                retrigger_q = f"{a} + {b} = ?"
                retrigger_sol = a + b
                self._wakeup_state = "idle"
                should_retrigger = True

        if should_retrigger:
            logger.warning("[AlarmEngine] User missed anti-oversleep confirmation! Re-triggering alarm.")
            try:
                await self.trigger_alarm(question=retrigger_q, solution=retrigger_sol)
            except Exception as e:
                logger.error(f"[AlarmEngine] Failed anti-oversleep re-trigger: {e}")

    async def cancel_alarm(self, session_id: str) -> Dict[str, Any]:
        """Cancels an active alarm session by ID."""
        async with self._lock:
            if not self._active_session or self._active_session.session_id != session_id:
                raise ValueError("stale_session")

            target_epoch = self._alarm_epoch + 1
            payload = {
                "action": "stop_alarm",
                "session_id": session_id,
                "epoch": target_epoch,
            }

            try:
                self._publish_alarm_mqtt(payload)
            except AlarmPublishError:
                logger.error("[AlarmEngine] Rollback cancel state due to MQTT publish failure.")
                raise

            self._alarm_epoch = target_epoch
            self._active_session = None
            logger.info(f"[AlarmEngine] Math Alarm cancelled (session={session_id}, epoch={target_epoch})")
            return {"success": True, "epoch": target_epoch, "message": "Alarm cancelled."}

    async def emergency_stop(self, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Unconditionally silences hardware and clears any active session."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            target_epoch = self._alarm_epoch + 1
            payload = {
                "action": "stop_alarm",
                "epoch": target_epoch,
                "emergency": True,
                "stop_all_audio": True,
                "cmd_id": cid,
            }

            try:
                self._publish_alarm_mqtt(payload)
            except AlarmPublishError:
                logger.error("[AlarmEngine] Rollback emergency stop state due to MQTT publish failure.")
                raise

            self._alarm_epoch = target_epoch
            self._active_session = None
            self._wakeup_state = "idle"
            self._wakeup_check_at = 0.0
            self._wakeup_deadline = 0.0
            logger.info(f"[AlarmEngine] Emergency Stop executed (epoch={target_epoch}, cmd_id={cid})")
            return {"success": True, "epoch": target_epoch, "cmd_id": cid, "message": "Emergency stop signal sent."}

    async def trigger_buzz(self, duration: int = 250, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Triggers a short test tone on the configured station speaker or buzzer."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            payload = {
                "action": "buzz",
                "duration": max(50, min(5000, int(duration))),
                "cmd_id": cid,
            }
            self._publish_alarm_mqtt(payload)
            return {"success": True, "duration": payload["duration"], "cmd_id": cid}

    async def play_morse(self, pattern: str, unit_ms: int = 60, freq: int = 1000, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Sends a Morse code playback command to the ESP32 station."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            cleaned_pattern = pattern.strip()[:500]
            unit = max(20, min(500, int(unit_ms)))
            frequency = max(400, min(4000, int(freq)))
            payload = {
                "action": "morse_play",
                "pattern": cleaned_pattern,
                "unit_ms": unit,
                "freq": frequency,
                "cmd_id": cid,
            }
            self._publish_alarm_mqtt(payload)
            logger.info(f"[AlarmEngine] Morse playback dispatched: {len(cleaned_pattern)} symbols, unit={unit}ms")
            return {"success": True, "pattern": cleaned_pattern, "unit_ms": unit, "freq": frequency, "cmd_id": cid}

    async def play_melody(self, notes: Optional[List[List[int]]] = None, title: str = "Melody", cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Asks the ESP32 to play a MIDI melody on the speaker or buzzer."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            clean_title = str(title or "Melody").strip()[:64] or "Melody"
            payload: Dict[str, Any] = {"action": "melody_play", "title": clean_title, "cmd_id": cid}
            sanitized_notes: List[List[int]] = []
            if notes:
                for pair in notes[:512]:
                    if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                        continue
                    try:
                        freq = max(0, min(8000, int(pair[0])))
                        dur = max(20, min(10000, int(pair[1])))
                        sanitized_notes.append([freq, dur])
                    except (TypeError, ValueError):
                        continue
                if not sanitized_notes:
                    raise ValueError("melody_notes_empty")
                payload["notes"] = sanitized_notes
            payload_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            self._publish_alarm_mqtt(payload)
            logger.info(
                f"[AlarmEngine] Melody play dispatched: '{clean_title}' "
                f"({len(sanitized_notes) if sanitized_notes else 'builtin'} notes, {payload_bytes} B)"
            )
            return {
                "success": True,
                "title": clean_title,
                "note_count": len(sanitized_notes),
                "payload_bytes": payload_bytes,
                "cmd_id": cid,
            }

    async def stop_melody(self, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Stops active melody playback immediately."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            self._publish_alarm_mqtt({"action": "melody_stop", "cmd_id": cid})
            logger.info("[AlarmEngine] Melody stop dispatched.")
            return {"success": True, "cmd_id": cid, "message": "Melody playback stopped."}

    async def stop_morse(self, cmd_id: Optional[str] = None) -> Dict[str, Any]:
        """Stops any active Morse code playback immediately."""
        async with self._lock:
            cid = cmd_id or uuid.uuid4().hex[:12]
            payload = {
                "action": "morse_stop",
                "cmd_id": cid,
            }
            self._publish_alarm_mqtt(payload)
            logger.info("[AlarmEngine] Morse stop dispatched.")
            return {"success": True, "cmd_id": cid, "message": "Morse playback stopped."}


# Global singleton instance
alarm_engine = AlarmEngine()
