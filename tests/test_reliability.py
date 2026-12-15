import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from io import BytesIO

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cron_battery_guard as guard


class BatteryTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        for name, value in (("load_state", lambda: self.state), ("save_state", lambda state: None),
                            ("BOT_TOKEN", "test"), ("CHAT_ID", "test")):
            self.enterContext(patch.object(guard, name, value))

    def test_retry_after_timeout_and_negative_ack(self):
        with patch.object(guard, "get_battery_info", return_value=(60, "DISCHARGING", "USB", 49)), \
             patch("urllib.request.urlopen", side_effect=[TimeoutError(), BytesIO(b'{"ok":false}'),
                                                           BytesIO(b'{"ok":true}')]) as send:
            for _ in range(4):
                guard.main()
            self.assertEqual(send.call_count, 3)
            self.assertEqual(self.state["last_temp_level"], "CRITICA")

    def test_battery_recovery_requires_confirmation(self):
        self.state["last_battery_level"] = "BAJA"
        with patch.object(guard, "get_battery_info") as info, \
             patch.object(guard, "send_telegram_alert", side_effect=[False, True]) as send:
            info.return_value = (55, "DISCHARGING", "UNPLUGGED", 30)
            guard.main()
            send.assert_not_called()
            info.return_value = (55, "CHARGING", "USB", 30)
            guard.main()
            self.assertEqual(self.state["last_battery_level"], "BAJA")
            guard.main()
            self.assertIsNone(self.state["last_battery_level"])


class PublicConfigTests(unittest.TestCase):
    def test_explicit_provider_wins(self):
        import hermes_config
        with patch.dict(os.environ, {"DEFAULT_LLM_PROVIDER": "ollama", "DEEPSEEK_API_KEY": "test"}):
            self.assertEqual(hermes_config.get_llm_config()["provider"], "ollama")

    def test_only_confirmed_jobs_are_saved(self):
        import cron_job_radar as radar
        urls = ["https://infojobs.net/job/" + str(i) for i in range(17)]
        seen = {}
        with patch.object(radar, "load_seen_jobs", return_value=seen), \
             patch.object(radar, "save_seen_jobs") as save, \
             patch.object(radar, "robust_web_search", return_value=[{"url": u} for u in urls]), \
             patch.object(radar, "process_with_llm", side_effect=["", urls[0], f"[Oferta]({urls[10]})"]), \
             patch.object(radar, "send_telegram", side_effect=[False, True]):
            radar.main()
            radar.main()
            self.assertFalse(seen)
            save.assert_not_called()
            radar.main()
            self.assertEqual(set(seen), {urls[10]})
