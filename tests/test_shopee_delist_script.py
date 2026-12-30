"""用 Node 运行 shopee_delist.mjs，浏览器（profiles / createTaskSpace / page）全部是假的，不会碰真实 Shopee。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.operations import delist

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 运行下架脚本的模拟测试")

SCRIPT = Path(delist.__file__).with_name("shopee_delist.mjs")
PROFILES = [
    {"id": "Profile 2", "name": "梁玮 江", "isDefault": False},
    {"id": "Profile 1", "name": "您的 Chrome", "isDefault": True},
]

# 假浏览器：inspect 按阶段依次返回预设结果；timeoutStage 阶段的 waitForFunction 抛 TimeoutError。
PRELUDE = r"""
const scenario = __SCENARIO__;
const queues = scenario.inspect || {};
let currentUrl = "https://seller.shopee.cn/portal/product/list/all";
const fakePage = {
  goto: async () => { if (scenario.gotoUrl) currentUrl = scenario.gotoUrl; },
  url: async () => currentUrl,
  waitForFunction: async () => {
    if (scenario.timeoutStage && scenario.timeoutStage === stage) {
      const err = new Error("Timeout 30000ms exceeded");
      err.name = "TimeoutError";
      throw err;
    }
  },
  evaluate: async (fn, args) => {
    if (args && args.stage) {
      const queue = queues[args.stage] || [];
      return queue.length ? queue.shift() : "matched";
    }
    return scenario.toast || "";
  },
  click: async (selector, options) => console.log("<<<CLICK>>>" + (options && options.label)),
  fill: async () => {},
};
globalThis.profiles = async () => {
  if (scenario.profilesError) throw new Error("profiles unavailable");
  return scenario.profiles;
};
globalThis.createTaskSpace = async (name, options) => {
  console.log("<<<SPACE>>>" + JSON.stringify(options === undefined ? null : options));
  return {page: () => fakePage, finish: async () => {}};
};
"""


def run_script(scenario, *, profile_id="", read_only=False):
    config = json.dumps({"itemId": "70000000013", "shop": "台湾虾皮 / test", "title": "耳環",
                         "readOnly": read_only, "profileId": profile_id}, ensure_ascii=False)
    body = SCRIPT.read_text(encoding="utf-8").replace("__DELIST_CONFIG__", config)
    prelude = PRELUDE.replace("__SCENARIO__", json.dumps({"profiles": PROFILES, **scenario}, ensure_ascii=False))
    done = subprocess.run([NODE, "--input-type=module"], input=(prelude + body).encode("utf-8"),
                          capture_output=True, timeout=60)
    output = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
    reports = [json.loads(x) for x in re.findall(r"<<<DELIST>>>([^\r\n]+)<<<END>>>", output)]
    spaces = [json.loads(x) for x in re.findall(r"<<<SPACE>>>([^\r\n]+)", output)]
    clicks = re.findall(r"<<<CLICK>>>([^\r\n]+)", output)
    assert len(reports) == 1, output
    return reports[0], spaces, clicks


def test_still_listed_after_click_reports_stage_code():
    report, spaces, clicks = run_script({"inspect": {"identity": ["matched", "matched"]}})
    assert report["state"] == "retry"
    assert report["code"] == "still_listed_after_click"
    assert report["message"].startswith("[still_listed_after_click]")
    assert spaces == [{"profileId": "Profile 1"}]  # 未配置时固定到 isDefault 的 Profile 1
    assert "Confirm approved delisting" in clicks


def test_missing_confirm_dialog_reports_no_dialog():
    report, _, _ = run_script({"inspect": {"identity": ["matched", "matched"], "confirm": ["no_dialog"]}})
    assert (report["state"], report["code"]) == ("retry", "no_dialog")


def test_missing_menu_reports_menu_not_found():
    report, _, clicks = run_script({"inspect": {"menu": ["loading"]}})
    assert (report["state"], report["code"]) == ("retry", "menu_not_found")
    assert clicks == ["Filter exact product ID"]  # 只做了筛选，没有打开菜单或点下架


def test_lookup_timeout_reports_timeout_stage():
    report, _, _ = run_script({"timeoutStage": "lookup_before"})
    assert (report["state"], report["code"]) == ("retry", "timeout@lookup_before")
    assert "Timeout" in report["message"]


def test_login_redirect_reports_waiting_login_with_profile():
    report, _, clicks = run_script({"gotoUrl": "https://seller.shopee.cn/account/signin?next=x"})
    assert report["state"] == "waiting_login"
    assert report["code"] == "login_required@lookup_before"
    assert "Profile 1" in report["message"]
    assert clicks == []


def test_unlisted_after_click_is_confirmed():
    report, _, _ = run_script({"inspect": {"identity": ["matched", "unlisted"]}})
    assert report["state"] == "confirmed"


def test_read_only_never_clicks_delist():
    report, _, clicks = run_script({}, read_only=True)
    assert (report["state"], report["code"]) == ("blocked", "read_only_verified")
    assert "Delist the approved product" not in clicks


@pytest.mark.parametrize(("configured", "scenario", "expected"), [
    ("Profile 2", {}, "Profile 2"),                    # 显式配置优先
    ("您的 Chrome", {}, "Profile 1"),                   # 也接受 Profile 名称
    ("Profile 9", {}, "Profile 1"),                    # 配置不存在时回落 isDefault
    ("", {"profilesError": True}, "Profile 1"),        # profiles() 不可用时仍固定 Profile 1
    ("Profile 2", {"profilesError": True}, "Profile 2"),
])
def test_profile_resolution(configured, scenario, expected):
    _, spaces, _ = run_script({**scenario, "inspect": {"identity": ["unlisted"]}}, profile_id=configured)
    assert spaces == [{"profileId": expected}]
