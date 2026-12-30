const config = __DELIST_CONFIG__;
const shopControl = ".shop-switcher .shop-select .shop-name-text";
const search = 'input[placeholder*="商品ID"]';
const productList = "https://seller.shopee.cn/portal/product/list/all";
const loginPath = /\/(?:account\/(?:signin|login|verify)|verify)(?:\/|$)/;
let task = null;
let page = null;
let stage = "init";
let profileId = "";
const DEFAULT_PROFILE = "Profile 1";

// code 是便于排错的阶段码（如 still_listed_after_click、no_dialog、menu_not_found、timeout@lookup_before）。
function report(state, message, code = state) {
  const text = `[${code}] ${message}`;
  console.log("<<<DELIST>>>" + JSON.stringify({state, message: text, code, stage, profileId}) + "<<<END>>>");
}

// 只为 Shopee 下架脚本固定 Profile：优先任务配置（环境变量 / business.toml），
// 找不到时回落到 isDefault 的 Profile（「您的 Chrome」即 Profile 1），不影响妙手脚本。
async function resolveProfile() {
  const wanted = String(config.profileId || "").trim();
  let list = [];
  try {
    const raw = await profiles();
    list = Array.isArray(raw) ? raw : (Array.isArray(raw?.profiles) ? raw.profiles : []);
  } catch {
    list = [];
  }
  const idOf = entry => String(entry?.id ?? entry?.profileId ?? "").trim();
  if (!list.length) return wanted || DEFAULT_PROFILE;
  const chosen = wanted && list.find(entry => idOf(entry) === wanted || String(entry?.name || "").trim() === wanted);
  if (chosen) return idOf(chosen);
  const fallback = list.find(entry => entry?.isDefault) || list.find(entry => idOf(entry) === DEFAULT_PROFILE);
  return fallback ? idOf(fallback) : (wanted || DEFAULT_PROFILE);
}

const isLoginPage = async () => (page ? loginPath.test(new URL(await page.url()).pathname) : false);

function readToast() {
  return page.evaluate(() => {
    const visible = element => element.getClientRects().length > 0 && getComputedStyle(element).visibility === "visible";
    const texts = [...document.querySelectorAll('.eds-message, .eds-notification, [role="alert"], .eds-toast')]
      .filter(visible)
      .map(element => element.innerText.trim().replace(/\s+/g, " "))
      .filter(Boolean);
    return [...new Set(texts)].join(" | ").slice(0, 120);
  }).catch(() => "");
}

function inspect(stageName) {
  return page.evaluate(({itemId, shop, title, shopControl, stage: currentStage}) => {
    const visible = element => element.getClientRects().length > 0 && getComputedStyle(element).visibility === "visible";
    const visibleIn = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
    const clean = text => text.trim().replace(/\s+/g, " ");
    const stores = visibleIn(document, shopControl);
    if (stores.length !== 1 || !stores[0].innerText.trim()) return "loading";
    if (clean(stores[0].innerText) !== clean(shop)) return "wrong_shop";
    if (currentStage === "shop") return "matched";

    const ids = visibleIn(document, ".item-id");
    const item = ids.length === 1 && clean(ids[0].innerText) === "商品ID: " + itemId ? ids[0] : null;
    const row = item?.closest("tr");
    const table = row?.closest(".eds-table.product-list-view");
    const productName = item?.closest(".product-name");
    const displayedTitle = productName?.querySelector(".product-name-text")?.innerText.trim();
    if (!table || !displayedTitle) return "loading";
    if (clean(displayedTitle) !== clean(title)) return "wrong_title";
    if (productName.querySelector(".product-name-top-banner-wrap")?.innerText.trim() === "未上架") return "unlisted";
    if (currentStage === "identity") return "matched";

    const menus = visibleIn(document, ".more-dropdown-menu");
    const dialogs = visibleIn(document, '[role="dialog"], .eds-modal').filter(dialog => dialog.innerText.trim());
    let candidates;
    if (currentStage === "menu") {
      if (dialogs.length || menus.length) return "ambiguous";
      // Shopee 以固定列显示操作按钮。只接受同一结果表内的唯一可见操作行。
      candidates = visibleIn(table, ".list-view-action .eds-dropdown > button")
        .filter(button => !button.disabled && button.innerText.trim() === "更多");
    } else if (currentStage === "delist") {
      if (dialogs.length || menus.length !== 1) return "ambiguous";
      candidates = visibleIn(menus[0], ".eds-dropdown-item .eds-popover__ref")
        .filter(entry => entry.innerText.trim() === "下架");
    } else {
      if (!dialogs.length) return "no_dialog";
      const matching = dialogs.filter(dialog =>
        /(?:确认|确定|是否)[^。\n]{0,45}下架|下架(?:商品|所选商品)\s*[？?]/.test(dialog.innerText));
      const dialog = matching.find(element => matching.every(other => other.contains(element)));
      if (!dialog || dialogs.some(other => !other.contains(dialog) && !dialog.contains(other))) return "ambiguous";
      candidates = visibleIn(dialog, "button").filter(button => !button.disabled &&
        ["确认", "确定", "下架", "确认下架", "确定下架"].includes(button.innerText.trim()));
    }
    if (candidates.length !== 1) return "ambiguous";
    document.querySelectorAll("[data-ecm-delist]").forEach(element => element.removeAttribute("data-ecm-delist"));
    candidates[0].setAttribute("data-ecm-delist", currentStage);
    return "matched";
  }, {...config, shopControl, stage: stageName});
}

async function lookup() {
  await page.goto(productList, {timeout: 25000});
  await page.waitForFunction(({shopControl, search, loginPath}) => new RegExp(loginPath).test(location.pathname) ||
    Boolean(document.querySelector(search) && document.querySelector(shopControl)?.innerText.trim()),
  {shopControl, search, loginPath: loginPath.source}, {timeout: 30000});
  if (await isLoginPage()) return "login";
  const activeShop = await inspect("shop");
  if (activeShop !== "matched") return activeShop;
  await page.fill("loc=css:" + search, config.itemId);
  await page.click('text="套用"', {label: "Filter exact product ID"});
  await page.waitForFunction(itemId => {
    const ids = [...document.querySelectorAll(".item-id")].filter(id => id.getClientRects().length);
    return ids.length === 1 && ids[0].innerText.trim().replace(/\s+/g, " ") === "商品ID: " + itemId;
  }, config.itemId, {timeout: 12000});
  return inspect("identity");
}

const NOT_FOUND = {menu_locate: "menu_not_found", delist_locate: "delist_entry_not_found"};

function readFailure(state, context = stage, extra = "") {
  const suffix = extra ? `（页面提示：${extra}）` : "";
  switch (state) {
    case "wrong_shop": return report("blocked", "卖家中心当前店铺与批准记录不符", `wrong_shop@${context}`);
    case "wrong_title": return report("blocked", "该商品 ID 对应的卖家中心商品名称与批准记录不符", `wrong_title@${context}`);
    case "login": return report("waiting_login",
      `Shopee 卖家中心登录已失效，请在 Ego Browser「${profileId || DEFAULT_PROFILE}」中重新登录；恢复后后台会先回查商品状态`,
      `login_required@${context}`);
    case "unlisted": return report("confirmed", "卖家中心显示该商品为未上架", `unlisted@${context}`);
    case "ambiguous": return report("blocked", `卖家中心操作入口或确认框无法安全识别（阶段：${context}），请核对该商品`, `ambiguous@${context}`);
    case "still_listed": return report("retry", `点击下架后回查仍为上架状态${suffix}`, "still_listed_after_click");
    case "no_dialog": return report("retry", `点击下架后未出现确认框，回查仍为上架状态${suffix}`, "no_dialog");
    default: {
      const code = state === "loading" && NOT_FOUND[context] ? NOT_FOUND[context] : `${state}@${context}`;
      return report("retry", `暂时无法核对店铺、商品或下架状态（阶段：${context}，结果：${state}）${suffix}`, code);
    }
  }
}

async function delist() {
  if (!/^[0-9]{6,20}$/.test(config.itemId) || !config.shop || !config.title) {
    return report("blocked", "任务里的店铺、商品 ID 或商品名称不完整");
  }
  stage = "lookup_before";
  const before = await lookup();
  if (before !== "matched") return readFailure(before, stage);

  stage = "menu_locate";
  const menu = await inspect("menu");
  if (menu !== "matched") return readFailure(menu, stage);
  stage = "menu_open";
  await page.click('loc=css:[data-ecm-delist="menu"]', {label: "Open approved product menu"});
  await page.waitForFunction(() =>
    [...document.querySelectorAll(".more-dropdown-menu .eds-popover__ref")].some(
      entry => entry.getClientRects().length && entry.innerText.trim() === "下架"),
  undefined, {timeout: 6000});
  stage = "delist_locate";
  const entry = await inspect("delist");
  if (entry !== "matched") return readFailure(entry, stage);
  if (config.readOnly) return report("blocked", "只读核验：店铺、商品 ID、名称和下架菜单匹配", "read_only_verified");
  stage = "delist_click";
  await page.click('loc=css:[data-ecm-delist="delist"]', {label: "Delist the approved product"});

  try {
    await page.waitForFunction(() =>
      [...document.querySelectorAll('[role="dialog"], .eds-modal')].some(
        dialog => dialog.getClientRects().length && getComputedStyle(dialog).visibility === "visible" && dialog.innerText.trim()) ||
      document.querySelector(".item-id")?.closest(".product-name")
        ?.querySelector(".product-name-top-banner-wrap")?.innerText.trim() === "未上架",
    undefined, {timeout: 6000});
  } catch {
    // 部分卖家中心版本直接执行，随后重新查询状态。
  }
  stage = "confirm";
  const confirmation = await inspect("confirm");
  if (confirmation === "matched") {
    await page.click('loc=css:[data-ecm-delist="confirm"]', {label: "Confirm approved delisting"});
    try {
      await page.waitForFunction(() => {
        const banner = document.querySelector(".item-id")?.closest(".product-name")
          ?.querySelector(".product-name-top-banner-wrap")?.innerText.trim();
        if (banner === "未上架") return true;
        return ![...document.querySelectorAll('[role="dialog"], .eds-modal')].some(
          dialog => dialog.getClientRects().length && getComputedStyle(dialog).visibility === "visible" && dialog.innerText.trim());
      }, undefined, {timeout: 6000});
    } catch {
      // 确认弹窗关闭超时，继续读取提示并回查状态。
    }
  } else if (["wrong_shop", "wrong_title", "ambiguous"].includes(confirmation)) {
    return readFailure(confirmation, stage);
  }
  const toast = await readToast();
  await new Promise(resolve => setTimeout(resolve, 800));
  stage = "lookup_after";
  const after = await lookup();
  if (after === "matched") return readFailure(confirmation === "no_dialog" ? "no_dialog" : "still_listed", stage, toast);
  return readFailure(after, stage, toast);
}

try {
  stage = "profile";
  profileId = await resolveProfile();
  stage = "open_space";
  task = await createTaskSpace("Shopee delist " + config.itemId + " " + Date.now(), {profileId});
  page = task.page("p1");
  await delist();
} catch (err) {
  if (await isLoginPage().catch(() => false)) {
    readFailure("login", stage);
  } else {
    const reason = String(err?.message || err || "unknown").replace(/\s+/g, " ").slice(0, 120);
    const timedOut = err?.name === "TimeoutError" || /time(?:d)?\s*out|超时/i.test(reason);
    report("retry", `暂时无法核对店铺、商品或下架状态（阶段：${stage}，原因：${reason}）`,
      `${timedOut ? "timeout" : "error"}@${stage}`);
  }
} finally {
  if (task) await task.finish({keep: []});
}
