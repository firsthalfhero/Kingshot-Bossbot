"""intel_deploy: runs the deploy flow of ksbot/intel_deploy.py. Ships OFF and is locked twice more.

Whatever `enabled` says, nothing touches the game unless ksbot.intel_deploy.INTEL_DEPLOY_ENABLED (code) and
tasks.intel_deploy.intel_deploy_enabled (config) are both true; with a lock closed a run is a quiet "skipped".
Its gate lets through the Intel navigation names, `intel_pin` and the two deploy button names; the last two
are not in safety.NAV_TARGETS, so TapGate refuses them until the User approves entries (see the module).
"""
from __future__ import annotations

from datetime import timedelta

from ksbot import intel_deploy as D
from ksbot.tasks.base import Context, TaskResult
from ksbot.tasks.intel_survey import INTEL_NAV, describe
from ksbot.tasks.reward_collector import Collector, Run
from ksbot.rewards import intel_pins as IP


class IntelDeployTask(Collector):
    name = "intel_deploy"
    NAV = INTEL_NAV | {"intel_pin", D.BTN_DEPLOY, D.BTN_MARCH}
    BUTTONS = frozenset()
    REQUIRED_TEMPLATES = ("intel_compass_world",)

    def __init__(self, config, reader: D.ScreenReader | None = None) -> None:
        super().__init__(config)
        self.reader = reader or D.MapOnlyReader()
        self._wake = None

    def run(self, ctx: Context) -> TaskResult:
        now = ctx.now()
        if not D.deploy_allowed(self.cfg):
            notes = "deploy is locked off by the hard flag; nothing touched"
            ctx.log.info("intel_deploy: %s", notes)
            return TaskResult("skipped", now + timedelta(hours=self.cfg.interval_hours), notes)
        self._wake = None
        res = super().run(ctx)
        if self._wake is not None:
            if ctx.live:
                ctx.state.reward_due[self.name] = self._wake
            return TaskResult(res.status, self._wake, res.notes)
        return res

    def collect(self, run: Run) -> None:
        frame = run.open_intel()
        scr = IP.parse_intel_screen(frame)
        if scr is not None:
            run.ctx.log.info("intel_deploy: %s", describe(scr))
        flow = D.DeployFlow(run, self.reader, self.cfg)
        result = flow.run_once(frame)
        self._wake = result.wake
        run.note(f"{result.outcome}: {result.note}")
