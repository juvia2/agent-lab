"""연구자가 '이 실험은 한도 없이 끝까지'라고 한 실험(LAB_RULES 3-1절): 한도 해제, 인프라 정지 자동 재개, 표시 권한."""
import time

import pytest

from lab import watch
from lab.director import Director
from lab.llm import BudgetExceeded
from test_pipeline import submit


class CoolingClient:
    def __init__(self):
        self.resets = 0

    def reset_cooldowns(self):
        self.resets += 1


def test_unlimited_experiment_is_not_capped(make_lab):
    lab, _ = make_lab({}, token_budget=1000, token_budget_max=1000)
    eid = submit(lab)["id"]
    lab.set_budget_unlimited(eid)
    lab._usage_cb(eid)(50_000)                      # 자동 증액 한도를 훨씬 넘어도 멈추지 않는다
    assert lab.ledger.get(eid)["tokens_used"] == 50_000
    assert lab.ledger.get(eid)["token_budget"] == 1000


def test_limited_experiment_still_stops_at_cap(make_lab):
    lab, _ = make_lab({}, token_budget=1000, token_budget_max=1000)
    eid = submit(lab)["id"]
    with pytest.raises(BudgetExceeded):
        lab._usage_cb(eid)(1500)


def test_unlimited_infra_stop_retries_again_without_asking(make_lab):
    lab, notifier = make_lab({}, watchdog_min=30)
    eid = submit(lab)["id"]
    lab.set_budget_unlimited(eid)
    lab.ledger.update(eid, phase="execute")
    for _ in range(3):
        lab._halt(eid, "infra", "사용 한도", status="paused")
        assert not any("결정 필요" in t for _, t, _ in notifier.sent)       # 반복 정지도 결정 요청으로 올리지 않는다
        acted = watch.watchdog_tick(lab, now=time.time() + 7200)
        assert acted == [eid]                                                 # 매번 재개(한 번으로 끝나지 않는다)
        assert lab.ledger.get(eid)["status"] == "queued"


def test_automatic_resume_keeps_cooldowns(make_lab):
    lab, _ = make_lab({}, watchdog_min=30)
    client = CoolingClient()
    lab.client = client
    eid = submit(lab)["id"]
    lab.set_budget_unlimited(eid)
    lab._halt(eid, "infra", "사용 한도", status="paused")
    watch.watchdog_tick(lab, now=time.time() + 7200)
    assert client.resets == 0                       # 자동 재개는 모델 쿨다운을 지우지 않는다(리셋 시각까지 기다림)
    lab._halt(eid, "infra", "사용 한도", status="paused")                       # 다시 멈춘 뒤
    lab.resume(eid)                                 # 연구자가 직접 /resume 하면 예전처럼 지운다
    assert client.resets == 1


def test_ordinary_infra_stop_still_retries_only_once(make_lab):
    lab, notifier = make_lab({}, watchdog_min=30)
    eid = submit(lab)["id"]
    lab.ledger.update(eid, phase="execute")
    lab._halt(eid, "infra", "사용 한도", status="paused")
    assert watch.watchdog_tick(lab, now=time.time() + 7200) == [eid]
    lab._halt(eid, "infra", "사용 한도", status="paused")
    assert watch.watchdog_tick(lab, now=time.time() + 14400) == []                # 표시가 없으면 한 번만
    assert any(t.startswith(f"**결정 필요** {eid}") for _, t, _ in notifier.sent)


def test_budget_paused_experiment_is_not_auto_resumed_by_flag_alone(make_lab):
    lab, _ = make_lab({}, token_budget=1000, token_budget_max=1000)
    eid = submit(lab)["id"]
    lab._halt(eid, "budget", "한도", status="paused")
    assert "/resume" in lab.set_budget_unlimited(eid)                         # 일시정지 상태면 /resume 안내
    assert lab.ledger.get(eid)["status"] == "paused"                          # 표시만으로는 다시 돌지 않는다
    assert watch.watchdog_tick(lab, now=time.time() + 7200) == []


def test_resume_of_budget_paused_unlimited_does_not_add_budget(make_lab):
    lab, _ = make_lab({}, token_budget=1000, token_budget_max=1000)
    eid = submit(lab)["id"]
    lab._halt(eid, "budget", "한도", status="paused")
    lab.set_budget_unlimited(eid)
    lab.resume(eid)
    assert lab.ledger.get(eid)["token_budget"] == 1000
    assert lab.ledger.get(eid)["status"] == "queued"


def test_director_only_sets_flag_from_that_experiments_thread(make_lab):
    lab, _ = make_lab({})
    eid = submit(lab, thread_id=5555)["id"]
    other = submit(lab, thread_id=6666)["id"]
    from lab.policy import set_policy
    set_policy(lab.cfg, eid, True)                  # 디스코드 전송이 허용된 실험만 연구자 요청을 받는다(기존 정책 가드)
    d = Director(lab)
    assert not d._tool("set_budget_unlimited", {"exp_id": eid}, 5555, None, 1).is_error
    assert lab._meta(eid).get("budget_unlimited") is True
    assert d._tool("set_budget_unlimited", {"exp_id": other}, 5555, None, 1).is_error   # 다른 실험 번호
    assert not lab._meta(other).get("budget_unlimited")
    assert d._tool("set_budget_unlimited", {"exp_id": other}, None, None, 1).is_error   # 스레드 밖
    assert d._tool("set_budget_unlimited", {"exp_id": other}, 6666, None, None).is_error  # 연구자 요청 아님
