import asyncio
import types
import unittest
from unittest.mock import patch

import textual
import textual._wait

from tests.conftest import _shorten_idle_wait


class TestShortenIdleWaitRefusesAnUnknownTextual(unittest.TestCase):
    def test_each_missing_name_is_refused_with_the_textual_version(self):
        for missing, present in (
            ("SLEEP_GRANULARITY", "SLEEP_IDLE"),
            ("SLEEP_IDLE", "SLEEP_GRANULARITY"),
        ):
            with self.subTest(missing=missing):
                module = types.SimpleNamespace(**{present: 1.0})

                with self.assertRaises(RuntimeError) as raised:
                    _shorten_idle_wait(module)

                self.assertIn(missing, str(raised.exception))
                self.assertIn(textual.__version__, str(raised.exception))
                self.assertEqual({present: 1.0}, vars(module))


class TestInstalledWaitForIdleReadsTheModuleValues(unittest.TestCase):
    def _sleeps_of_one_wait(self, granularity, idle, cpu_per_sleep):
        sleeps = []
        clock = {"wall": 0.0, "cpu": 0.0}

        async def sleep(seconds):
            sleeps.append(seconds)
            clock["wall"] += seconds
            clock["cpu"] += cpu_per_sleep

        with patch.multiple(
            textual._wait,
            SLEEP_GRANULARITY=granularity,
            SLEEP_IDLE=idle,
            sleep=sleep,
            monotonic=lambda: clock["wall"],
            process_time=lambda: clock["cpu"],
        ):
            asyncio.run(textual._wait.wait_for_idle(0, max_sleep=1))

        return sleeps

    def test_sleeps_in_steps_of_the_module_granularity(self):
        self.assertEqual([0.25], self._sleeps_of_one_wait(0.25, idle=0.5, cpu_per_sleep=0.125))

    def test_keeps_waiting_while_cpu_use_is_above_the_module_idle(self):
        self.assertEqual(
            [0.25] * 4, self._sleeps_of_one_wait(0.25, idle=0.0625, cpu_per_sleep=0.125)
        )


if __name__ == "__main__":
    unittest.main()
