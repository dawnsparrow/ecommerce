const config = __FULFILL_CONFIG__;
const ORDER_BASE = "https://erp.91miaoshou.com/order/package/index";
const LOGIN_SPACE_NAME = "Miaoshou login";
let orderSubmitAttempted = false;
let mainTask = null;
let mainTaskFinished = false;

function report(state, message, data = {}) {
  console.log("<<<FULFILL>>>" + JSON.stringify({ state, message, data }) + "<<<END>>>");
}

async function finishMainTask() {
  if (mainTask && !mainTaskFinished) {
    mainTaskFinished = true;
    await mainTask.finish({ keep: [] });
  }
}

async function ensureVisibleLoginPage() {
  if (config.keepLoginOpen === false) return { loginPageOpen: false };
  try {
    const spaces = await listTaskSpaces();
    const existing = spaces.find((s) => s.name === LOGIN_SPACE_NAME);
    if (existing) {
      return { loginPageOpen: true, loginSpaceReused: true, loginSpaceName: LOGIN_SPACE_NAME };
    }
    await finishMainTask().catch(() => {});
    const loginTask = await createTaskSpace(LOGIN_SPACE_NAME);
    const lp = loginTask.page("p1");
    try {
      await lp.goto(ORDER_BASE, { waitUntil: "domcontentloaded", timeout: 30000 });
    } catch (err) {
      if (!String(err?.message || err || "").includes("navigation committed")) throw err;
    }
    await loginTask.finish({ keep: ["p1"] });
    return { loginPageOpen: true, loginSpaceReused: false, loginSpaceName: LOGIN_SPACE_NAME };
  } catch (err) {
    return { loginPageOpen: false, loginPageError: String(err?.message || err || "") };
  }
}

async function reportWaitingLogin(message, extraData = {}) {
  const loginInfo = await ensureVisibleLoginPage();
  const baseMsg = message || "妙手 ERP 登录态已失效";
  const hint = loginInfo.loginPageOpen
    ? `已在 Ego Browser 保留「${LOGIN_SPACE_NAME}」登录页，请手动完成验证码登录`
    : "请在 Ego Browser 重新登录妙手 ERP";
  const fullMsg = baseMsg.includes(LOGIN_SPACE_NAME) ? baseMsg : `${baseMsg}，${hint}`;
  return report("waiting_login", fullMsg, { ...extraData, ...loginInfo });
}

function isLoginUrl(rawUrl) {
  try {
    const u = new URL(rawUrl);
    return u.pathname === "/" || u.searchParams.has("redirect");
  } catch {
    return false;
  }
}

async function dismissBlockingDialogs(page) {
  const businessKeywords = ["合并采购", "提交代打包", "代打包", "确定选中", "检查无误", "正在下单", "已成功下单"];
  const closeTexts = ["关闭", "我知道了", "知道了", "暂不", "以后再说", "跳过", "不再提示"];
  for (let i = 0; i < 5; i++) {
    const step = await page.evaluate(({ bizKws, btnTexts }) => {
      const isVisible = (el) => {
        if (!el || !el.getClientRects().length) return false;
        const s = getComputedStyle(el);
        return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity) !== 0;
      };
      const isBusiness = (el) => {
        const txt = el.innerText || "";
        return bizKws.some((k) => txt.includes(k));
      };
      const dialogs = [...document.querySelectorAll('.jx-dialog, .el-dialog, .jx-message-box, .el-message-box, [role="dialog"]')]
        .filter((d) => isVisible(d) && !isBusiness(d));
      for (const dlg of dialogs) {
        const headerBtn = [...dlg.querySelectorAll('.jx-dialog__headerbtn, .el-dialog__headerbtn, [aria-label*="关闭"], [aria-label*="Close"]')]
          .find((b) => isVisible(b));
        if (headerBtn) {
          headerBtn.click();
          return "clicked";
        }
        const textBtn = [...dlg.querySelectorAll("button")]
          .find((b) => isVisible(b) && btnTexts.includes((b.innerText || "").trim()));
        if (textBtn) {
          textBtn.click();
          return "clicked";
        }
      }
      const hasOverlay = [...document.querySelectorAll(".jx-overlay.jx-modal-dialog")]
        .some((ov) => isVisible(ov) && !isBusiness(ov));
      return hasOverlay ? "escape" : "none";
    }, { bizKws: businessKeywords, btnTexts: closeTexts });

    if (step === "clicked") {
      await page.waitForTimeout(300);
      continue;
    }
    if (step === "escape") {
      await page.keyboard.press("Escape").catch(() => {});
      await page.waitForTimeout(300);
      continue;
    }
    break;
  }
}

async function clickAfterDismiss(page, selector, opts) {
  await dismissBlockingDialogs(page);
  try {
    await page.click(selector, opts);
  } catch (err) {
    const msg = String(err?.message || err || "");
    if (!/intercepts pointer events|dialog|timed out/i.test(msg)) {
      throw err;
    }
    await dismissBlockingDialogs(page);
    await page.click(selector, opts);
  }
}

async function ensureSession(page, tab = "waitProcess") {
  try {
    await page.goto(`${ORDER_BASE}?appPackageTab=${tab}`, { waitUntil: "domcontentloaded", timeout: 30000 });
  } catch (err) {
    if (!String(err?.message || err || "").includes("navigation committed")) throw err;
  }
  await page.waitForFunction(() => {
    const u = new URL(location.href);
    if (u.pathname === "/" || u.searchParams.has("redirect")) return true;
    return Boolean(document.querySelector('input[placeholder*="手机号"], input[placeholder*="包裹号/订单号"], .jx-radio-group'));
  }, undefined, { timeout: 20000 });

  const url = await page.url();
  const hasLoginBox = await page.evaluate(() => Boolean(document.querySelector('input[placeholder*="手机号"]')));
  if (isLoginUrl(url) || hasLoginBox) return false;
  await dismissBlockingDialogs(page);
  return true;
}

function isAuthErrorPayload(payload) {
  if (!payload || typeof payload !== "object") return false;
  const code = String(payload.code || "").toLowerCase();
  const msg = String(payload.message || payload.reason || "");
  return code.includes("login") || (code.includes("auth") && msg.includes("登录")) || msg.includes("未登录") || msg.includes("请先登录");
}

async function callInPage(page, spec) {
  return page.evaluate(async ({ url, method, mode, body }) => {
    const opts = { method: method || "POST", credentials: "include", headers: {} };
    if ((method || "POST").toUpperCase() === "POST") {
      if (mode === "form") {
        opts.headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8";
        const sp = new URLSearchParams();
        for (const [k, v] of Object.entries(body || {})) {
          if (v === undefined || v === null) continue;
          if (Array.isArray(v)) {
            v.forEach((item, idx) => sp.append(`${k}[${idx}]`, typeof item === "object" ? JSON.stringify(item) : String(item)));
          } else if (typeof v === "object") {
            sp.append(k, JSON.stringify(v));
          } else {
            sp.append(k, String(v));
          }
        }
        opts.body = sp.toString();
      } else {
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(body || {});
      }
    }
    const resp = await fetch(url, opts);
    const text = await resp.text();
    let json = null;
    try { json = JSON.parse(text); } catch {}
    return { ok: resp.ok, status: resp.status, json, text: text.slice(0, 600) };
  }, spec);
}

async function apiGet(page, url) {
  const res = await callInPage(page, { url, method: "GET" });
  if (res.status === 401 || isAuthErrorPayload(res.json)) return { __waitingLogin: true };
  if (!res.ok || !res.json) throw new Error(`GET ${url} HTTP ${res.status}: ${res.text}`);
  return res.json;
}

async function apiForm(page, url, body) {
  const res = await callInPage(page, { url, method: "POST", mode: "form", body });
  if (res.status === 401 || isAuthErrorPayload(res.json)) return { __waitingLogin: true };
  if (!res.ok || !res.json) throw new Error(`POST(form) ${url} HTTP ${res.status}: ${res.text}`);
  return res.json;
}

function addressFullText(a) {
  return `${a.province || ""}${a.city || ""}${a.county || ""}${a.town || ""}${a.address || ""}`;
}

function sanitizeForwarder(fwd) {
  if (!fwd) return null;
  return {
    forwarderId: String(fwd.forwarderId || fwd.id || ""),
    forwarderName: String(fwd.forwarderName || fwd.forwarderProviderName || ""),
    contactName: String(fwd.contactName || ""),
    fullAddress: String(fwd.fullAddress || fwd.address || ""),
    isAutoDocking: Boolean(fwd.isAutoDocking),
  };
}

function findMatchingForwarder(list, forwarderName) {
  const fw = list || [];
  if (!fw.length) return null;
  const kw = String(forwarderName || "").trim();
  if (kw) {
    const matched = fw.filter((f) =>
      `${f.forwarderName || ""} ${f.forwarderProviderCustomName || ""} ${f.forwarderProviderName || ""} ${f.contactName || ""}`.includes(kw)
    );
    return matched.length ? matched[0] : null;
  }
  return fw.length === 1 ? fw[0] : null;
}

function collectCandidateAddresses(addrList, fwd, keyword) {
  const kw = String(keyword || "").trim();
  const candidates = [];
  if (fwd) {
    candidates.push({
      source: "forwarder",
      fullname: String(fwd.contactName || fwd.forwarderName || ""),
      fullAddress: String(fwd.fullAddress || fwd.address || ""),
      blob: `${fwd.contactName || ""} ${fwd.forwarderName || ""} ${fwd.fullAddress || fwd.address || ""}`,
    });
  }
  for (const a of addrList || []) {
    candidates.push({
      source: "1688_address",
      fullname: String(a.fullname || ""),
      fullAddress: addressFullText(a),
      blob: `${a.fullname || ""} ${addressFullText(a)}`,
    });
  }
  const seen = new Set();
  const hits = [];
  for (const c of candidates) {
    if (kw && !c.blob.includes(kw)) continue;
    const dedup = `${c.fullname}|${c.fullAddress}`;
    if (!seen.has(dedup)) {
      seen.add(dedup);
      hits.push({ source: c.source, fullname: c.fullname, fullAddress: c.fullAddress });
    }
  }
  return hits;
}

async function searchPackageByOrderSn(page, orderSn) {
  for (const tab of ["waitProcess", "waitPrint", "shipped", "all"]) {
    const res = await apiForm(page, "/api/order/package/render_list/searchOrderPackageList", {
      pageSize: 20,
      page: 1,
      platformOrderSnsRp: "eq",
      platformOrderSns: orderSn,
      source: "orderProcess",
      platform: "shopee",
      appPackageTab: tab,
      sortField: "gmtOrderStart",
      sortType: "desc",
    });
    if (res.__waitingLogin) return res;
    const pkgs = res.packageList || [];
    if (pkgs.length) return { package: pkgs[0], tab: tab === "all" ? "waitProcess" : tab };
  }
  return { package: null, tab: null };
}

async function queryPurchaseRecords(page, orderSn) {
  return apiForm(page, "/api/order/purchase/purchase_order/searchList", {
    pageSize: 20,
    page: 1,
    snType: "platformOrderSn",
    snValue: orderSn,
    snRp: "eq",
    purchaseOrderStatus: "all",
    sortType: "gmtPurchaseOrderStartDesc",
  });
}

function normalizeSpec(s) {
  return String(s || "").replace(/\s+/g, "").toLowerCase();
}

async function installXhrObserver(page) {
  await page.evaluate(() => {
    window.__fulfillObs = {
      preview: null,
      create: null,
      createTaskInit: null,
      createTask: null,
      createTaskSns: [],
      payUrl: "",
      forwarderPost: null,
      listLoadedCount: 0,
    };
    if (window.__fulfillPatched) return;
    window.__fulfillPatched = true;
    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function (m, u) {
      this.__obsUrl = String(u || "");
      return origOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function () {
      const u = this.__obsUrl || "";
      this.addEventListener("load", () => {
        if (!window.__fulfillObs) window.__fulfillObs = {};
        if (u.includes("searchOrderPackageList")) {
          window.__fulfillObs.listLoadedCount = (window.__fulfillObs.listLoadedCount || 0) + 1;
        }
        let parsed = null;
        try { parsed = JSON.parse(this.responseText || "null"); } catch {}
        if (!parsed) return;
        if (u.includes("getBatch1688CgOrderPreviewInfo")) {
          window.__fulfillObs.preview = parsed;
        } else if (u.includes("createBatchCreate1688CgOrderTask")) {
          window.__fulfillObs.createTaskInit = parsed;
        } else if (
          u.includes("batchCreate1688CgOrder")
          || u.includes("singleCreate1688CgOrderV2")
          || u.includes("singleCreate1688CgOrder")
        ) {
          window.__fulfillObs.create = parsed;
        } else if (u.includes("processBatchCreate1688CgOrderTask")) {
          window.__fulfillObs.createTask = parsed;
          const sns = Array.isArray(parsed.successPurchaseOrderSns) ? parsed.successPurchaseOrderSns : [];
          if (sns.length) {
            const seen = new Set(window.__fulfillObs.createTaskSns || []);
            for (const sn of sns) {
              if (sn) seen.add(String(sn));
            }
            window.__fulfillObs.createTaskSns = [...seen];
          }
        } else if (u.includes("get1688CgOrderPayUrl")) {
          if (parsed.payUrl) {
            window.__fulfillObs.payUrl = String(parsed.payUrl);
          }
        } else if (u.includes("manualPostOpOrdersToForwarder")) {
          window.__fulfillObs.forwarderPost = parsed;
        }
      });
      return origSend.apply(this, arguments);
    };
  });
}

async function filterUniqueOrderRow(page, orderSn) {
  const searchInput = 'input[placeholder*="包裹号/订单号"]';
  await page.waitForSelector(searchInput, { state: "visible", timeout: 15000 });
  await dismissBlockingDialogs(page);
  const beforeCount = await page.evaluate(() => window.__fulfillObs?.listLoadedCount || 0);
  await page.fill(searchInput, orderSn);
  await page.press(searchInput, "Enter");
  await page.waitForFunction(
    (prev) => (window.__fulfillObs?.listLoadedCount || 0) > prev,
    beforeCount,
    { timeout: 10000 }
  ).catch(() => {});
  await page.waitForTimeout(500);
  await page.waitForFunction((sn) => {
    const text = document.body.innerText || "";
    const pag = document.querySelector(".jx-pagination__total, .el-pagination__total");
    const pagMatch = pag ? pag.innerText.match(/(\d+)/) : null;
    const textMatch = text.match(/反选\s*(?:已选\s*\d+\s*\/\s*)?(\d+)\s*条/);
    const cnt = pagMatch ? Number(pagMatch[1]) : (textMatch ? Number(textMatch[1]) : null);
    return text.includes(sn) && cnt === 1;
  }, orderSn, { timeout: 8000 }).catch(() => {});

  const check = await page.evaluate((sn) => {
    const text = document.body.innerText || "";
    const hasOrder = text.includes(sn);
    const pag = document.querySelector(".jx-pagination__total, .el-pagination__total");
    const pagMatch = pag ? pag.innerText.match(/(\d+)/) : null;
    const textMatch = text.match(/反选\s*(?:已选\s*\d+\s*\/\s*)?(\d+)\s*条/);
    const count = pagMatch ? Number(pagMatch[1]) : (textMatch ? Number(textMatch[1]) : null);
    return { hasOrder, count };
  }, orderSn);

  if (!check.hasOrder || check.count !== 1) {
    return { ok: false, reason: `在妙手订单列表未能唯一定位订单 ${orderSn}（匹配条数：${check.count}）` };
  }
  await dismissBlockingDialogs(page);
  return { ok: true };
}

async function handleCheckSession(page) {
  const accRes = await apiGet(page, "/api/auth/reseller_account/getResellerAccountList?platform=ali1688");
  if (accRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const validAccs = (accRes.resellerAccountList || []).filter((a) => a.authStatus === "valid" && !Number(a.isExpire));
  const acc = validAccs[0] || (accRes.resellerAccountList || [])[0] || null;
  if (!acc) return report("blocked", "妙手里未找到有效的 1688 采购账号授权", { accounts: accRes.resellerAccountList || [] });

  const addrRes = await apiGet(page, `/api/order/purchase/get1688CgAddressList?platform=ali1688&resellerAccountId=${acc.resellerAccountId}`);
  if (addrRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");

  const fwdRes = await apiForm(page, "/api/order/forwarder/getForwarderList", {});
  if (fwdRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const fwd = findMatchingForwarder(fwdRes.forwarderList, config.forwarderName);
  const addrHits = collectCandidateAddresses(addrRes.addressList, fwd, config.addressKeyword);

  return report("ok", "妙手会话与采购账号正常", {
    account: { resellerAccountId: acc.resellerAccountId, accountName: acc.accountName, authStatus: acc.authStatus },
    addressMatched: addrHits.length >= 1,
    matchedAddresses: addrHits,
    forwarderBound: Boolean(fwd),
    forwarder: sanitizeForwarder(fwd),
    forwarderCount: (fwdRes.forwarderList || []).length,
  });
}

async function selectDropdownOption(page, selectCss, keyword, label) {
  await page.click(selectCss, { label: `Open ${label} dropdown` });
  await page.waitForFunction(
    () => [...document.querySelectorAll('.jx-select-dropdown__item, li[role="option"]')].some((el) => el.getClientRects().length),
    undefined,
    { timeout: 6000 }
  ).catch(() => {});

  const pick = await page.evaluate((kw) => {
    const opts = [...document.querySelectorAll('.jx-select-dropdown__item, li[role="option"]')].filter((el) => el.getClientRects().length);
    const hits = opts.filter((el) => !kw || el.innerText.includes(kw));
    if (hits.length !== 1) {
      return { ok: false, count: hits.length, options: opts.map((o) => o.innerText.trim().slice(0, 80)) };
    }
    hits[0].click();
    return { ok: true, selected: hits[0].innerText.trim() };
  }, keyword);

  if (!pick.ok) {
    return { ok: false, reason: `${label}未能唯一匹配关键字「${keyword}」（命中 ${pick.count} 条）` };
  }
  return pick;
}

async function clickDialogButton(page, dialogKeyword, buttonText) {
  return page.evaluate(({ dlgKw, btnTxt }) => {
    const dlg = [...document.querySelectorAll('.jx-dialog, .el-dialog, [role="dialog"]')]
      .find((d) => d.getClientRects().length && d.innerText.includes(dlgKw));
    if (!dlg) return { ok: false, reason: `未找到「${dlgKw}」弹窗` };
    const btn = [...dlg.querySelectorAll("button")]
      .find((b) => b.getClientRects().length && b.innerText.trim() === btnTxt);
    if (!btn) return { ok: false, reason: `弹窗中未找到「${btnTxt}」按钮` };
    if (btn.disabled || btn.classList.contains("is-disabled")) {
      return { ok: false, reason: `弹窗中「${btnTxt}」按钮当前不可点击` };
    }
    btn.click();
    return { ok: true };
  }, { dlgKw: dialogKeyword, btnTxt: buttonText });
}

async function handleKeepAlive(page) {
  const accRes = await apiGet(page, "/api/auth/reseller_account/getResellerAccountList?platform=ali1688");
  if (accRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const list = accRes.resellerAccountList || [];
  const valid1688Count = list.filter((a) => a.authStatus === "valid" && !Number(a.isExpire)).length;
  return report("ok", "妙手网页会话保活成功", { accountCount: list.length, valid1688Count });
}

async function handlePreviewOrCreate(page) {
  const pkgLookup = await searchPackageByOrderSn(page, config.orderSn);
  if (pkgLookup.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const pkg = pkgLookup.package;
  if (!pkg) return report("blocked", `妙手订单处理中未找到订单 ${config.orderSn}`);

  // 防重第 3 关：下单前回读妙手包裹采购状态
  if (pkg.appPurchaseStatus && String(pkg.appPurchaseStatus) !== "0") {
    const recRes = await queryPurchaseRecords(page, config.orderSn);
    return report("already_ordered", "妙手显示该包裹已存在关联 1688 采购单，跳过重复下单", {
      appPurchaseStatus: pkg.appPurchaseStatus,
      records: recRes.list || [],
    });
  }

  const accRes = await apiGet(page, "/api/auth/reseller_account/getResellerAccountList?platform=ali1688");
  if (accRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const acc = (accRes.resellerAccountList || []).find((a) => a.authStatus === "valid" && !Number(a.isExpire));
  if (!acc) return report("blocked", "妙手里 1688 采购账号授权无效或已过期，请先在妙手重新授权 1688");

  const fwdRes = await apiForm(page, "/api/order/forwarder/getForwarderList", {});
  const fwd = findMatchingForwarder(fwdRes.forwarderList, config.forwarderName);
  const addrRes = await apiGet(page, `/api/order/purchase/get1688CgAddressList?platform=ali1688&resellerAccountId=${acc.resellerAccountId}`);
  const addrHits = collectCandidateAddresses(addrRes.addressList, fwd, config.addressKeyword);
  if (!addrHits.length) {
    return report("blocked", `1688 收货地址或货代仓库未能匹配关键字「${config.addressKeyword}」`);
  }

  const opOrderPackageId = String(pkg.opOrderPackageId || config.packageId);
  const cgRes = await apiForm(page, "/api/order/purchase/getBatchCg1688InfoV2", {
    opOrderPackageIds: opOrderPackageId,
    platform: "ali1688",
    resellerAccountId: acc.resellerAccountId,
  });
  if (cgRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const cgMap = cgRes.shopIdPlatformItemIdAndGetAli1688SourceRetMap || {};

  let transItems = {};
  try {
    const transRes = await apiForm(page, "/api/order/package/getTranslatedOpOrderPackageList", {
      opOrderPackageIds: [opOrderPackageId],
    });
    transItems = ((transRes.packageList || [])[0] || {}).items || {};
  } catch {}

  const resolvedLines = [];
  for (const item of config.items || []) {
    const entry = cgMap[`${config.shopId}${item.platformItemId}`] || {};
    const sourceItem = (entry.sourceItemList || []).find((s) => String(s.productInfo?.sourceItemId) === String(item.sourceItemId))
      || (entry.sourceItemList || [])[0]
      || null;
    const pInfo = sourceItem?.productInfo;
    if (!pInfo) {
      return report("blocked", `妙手未能读取 1688 货源 ${item.sourceItemId} 的实时商品详情`);
    }
    const skus = pInfo.skus || [];
    const cnName = transItems[String(item.opOrderItemId)]?.skuSubCnName || "";
    const matchedSku = skus.find((s) => String(s.sourceSkuId) === String(item.sourceSkuId))
      || skus.find((s) => String(s.specId) === String(item.sourceSpecId))
      || (cnName ? skus.find((s) => normalizeSpec(s.skuSubName) === normalizeSpec(cnName)) : null)
      || (skus.length === 1 && !item.skuSubName ? skus[0] : null);
    if (!matchedSku) {
      return report("blocked", `妙手 1688 实时规格列表未找到唯一匹配（SKU ${item.sourceSkuId} / ${item.skuSubName}）`);
    }
    if (matchedSku.stock !== undefined && matchedSku.stock !== null && Number(matchedSku.stock) < Number(item.quantity)) {
      return report("blocked", `1688 实时库存不足（${matchedSku.skuSubName} 库存 ${matchedSku.stock} < ${item.quantity}）`);
    }
    resolvedLines.push({
      opOrderItemId: String(item.opOrderItemId),
      sourceItemId: String(pInfo.sourceItemId),
      sourceSkuId: String(matchedSku.sourceSkuId),
      sourceSpecId: String(matchedSku.specId || ""),
      skuSubName: String(matchedSku.skuSubName || ""),
      imageUrl: String(matchedSku.sourceImgUrl || matchedSku.picUrl || ""),
      sellerLoginId: String(pInfo.sellerLoginId || ""),
      unitPrice: Number(matchedSku.consignPrice ?? matchedSku.price ?? 0),
      stock: matchedSku.stock ?? null,
      quantity: Number(item.quantity),
    });
  }

  // 切换到包裹所在 tab，挂载被动监听并筛选目标唯一订单
  if (pkgLookup.tab && pkgLookup.tab !== "waitProcess") {
    await ensureSession(page, pkgLookup.tab);
  }
  await installXhrObserver(page);
  const filtered = await filterUniqueOrderRow(page, config.orderSn);
  if (!filtered.ok) return report("blocked", filtered.reason);

  await clickAfterDismiss(page, 'text="全选"', { label: "Select unique filtered order" });
  let selectedOk = await page.waitForFunction(
    () => /已选\s*1(?:\s*\/\s*1)?\s*条/.test(document.body.innerText || ""),
    undefined,
    { timeout: 5000 }
  ).then(() => true).catch(() => false);
  if (!selectedOk) {
    await clickAfterDismiss(page, 'text="全选"', { label: "Retry select unique filtered order" });
    selectedOk = await page.waitForFunction(
      () => /已选\s*1(?:\s*\/\s*1)?\s*条/.test(document.body.innerText || ""),
      undefined,
      { timeout: 5000 }
    ).then(() => true).catch(() => false);
  }
  if (!selectedOk) {
    return report("blocked", `筛选订单 ${config.orderSn} 后未能勾选该订单（未显示「已选 1 / 1 条」）`);
  }
  await clickAfterDismiss(page, 'text="合并采购(1688)"', { label: "Open 1688 merge purchase dialog" });

  await page.waitForFunction(
    () => [...document.querySelectorAll('.jx-dialog, .el-dialog, [role="dialog"]')].some((d) => d.getClientRects().length && d.innerText.includes("合并采购")),
    undefined,
    { timeout: 15000 }
  );
  await page.waitForTimeout(1500);

  // 1. 校验或选择货代
  const fwdSelectInfo = await page.evaluate((kw) => {
    const dlg = [...document.querySelectorAll('.jx-dialog, .el-dialog, [role="dialog"]')].find((d) => d.getClientRects().length && d.innerText.includes("合并采购"));
    const el = dlg?.querySelector('.forwarder-select');
    const txt = `${el?.innerText || ""} ${el?.querySelector("input")?.value || ""}`.trim();
    return { text: txt, matched: Boolean(el && kw && txt.includes(kw)) };
  }, config.forwarderName || "");

  if (config.forwarderName && !fwdSelectInfo.matched) {
    const fwdPick = await selectDropdownOption(page, 'css=.jx-select.forwarder-select >> nth=0', config.forwarderName, "货代");
    if (!fwdPick.ok) return report("blocked", fwdPick.reason);
    await page.waitForTimeout(500);
  }

  // 2. 选择收件地址（必须唯一命中 keyword）
  const addrPick = await selectDropdownOption(page, 'css=.jx-select.address-select >> nth=0', config.addressKeyword, "收件地址");
  if (!addrPick.ok) return report("blocked", addrPick.reason);
  await page.waitForTimeout(500);

  // 3. 逐行选择 1688 规格与数量
  await page.evaluate(() => { window.__fulfillObs.preview = null; });
  for (let i = 0; i < resolvedLines.length; i++) {
    const line = resolvedLines[i];
    const opened = await page.evaluate(({ sourceItemId, rowIndex }) => {
      const dlg = [...document.querySelectorAll('.jx-dialog, .el-dialog, [role="dialog"]')].find((d) => d.getClientRects().length && d.innerText.includes("合并采购"));
      if (!dlg) return false;
      const triggers = [...dlg.querySelectorAll("a, button, span")].filter((el) => el.getClientRects().length && el.innerText.trim() === "添加采购规格");
      let target = null;
      if (triggers.length === 1) {
        target = triggers[0];
      } else {
        target = triggers.find((t) => t.closest("tr, .product-item, .goods-item")?.innerText.includes(sourceItemId)) || triggers[rowIndex] || null;
      }
      if (target) { target.click(); return true; }
      return false;
    }, { sourceItemId: line.sourceItemId, rowIndex: i });
    if (!opened) return report("blocked", `未找到货源 ${line.sourceItemId} 的「添加采购规格」按钮`);

    await page.waitForFunction(
      () => [...document.querySelectorAll('.jx-popover, .jx-popper, .el-popover, [role="tooltip"]')].some((p) => p.getClientRects().length && p.innerText.includes("确定选中")),
      undefined,
      { timeout: 8000 }
    );
    await page.waitForTimeout(300);

    const specPick = await page.evaluate(({ skuName, qty }) => {
      const pop = [...document.querySelectorAll('.jx-popover, .jx-popper, .el-popover, [role="tooltip"]')].find((p) => p.getClientRects().length && p.innerText.includes("确定选中"));
      if (!pop) return { ok: false, reason: "规格弹窗未打开" };
      const norm = (s) => String(s || "").replace(/\s+/g, "").toLowerCase();
      const targetNorm = norm(skuName);
      const candidates = [...pop.querySelectorAll("span, div, li, button")].filter((el) => {
        if (!el.getClientRects().length) return false;
        const t = norm(el.innerText);
        return t === targetNorm;
      });
      if (!candidates.length) return { ok: false, reason: `规格弹窗中未找到「${skuName}」` };
      candidates[candidates.length - 1].click();

      if (qty > 1) {
        const inputs = [...pop.querySelectorAll("input")].filter((inp) => inp.getClientRects().length && !inp.disabled);
        const qtyInp = inputs[inputs.length - 1];
        if (!qtyInp) return { ok: false, reason: "规格弹窗中未找到采购数量输入框" };
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
        setter.call(qtyInp, String(qty));
        qtyInp.dispatchEvent(new Event("input", { bubbles: true }));
        qtyInp.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return { ok: true };
    }, { skuName: line.skuSubName, qty: line.quantity });

    if (!specPick.ok) return report("blocked", specPick.reason);
    await page.waitForTimeout(300);

    const specConfirm = await page.evaluate(() => {
      const pop = [...document.querySelectorAll('.jx-popover, .jx-popper, .el-popover, [role="tooltip"]')].find((p) => p.getClientRects().length && p.innerText.includes("确定选中"));
      if (!pop) return { ok: false, reason: "规格弹窗已关闭，未能点击「确定选中」" };
      const okBtn = [...pop.querySelectorAll("button")].find((b) => b.getClientRects().length && b.innerText.trim() === "确定选中");
      if (!okBtn) return { ok: false, reason: "未找到「确定选中」按钮" };
      okBtn.click();
      return { ok: true };
    });
    if (!specConfirm.ok) return report("blocked", specConfirm.reason);
    await page.waitForTimeout(500);
  }

  // 4. 点击「预览采购单」并等待被动捕获的真实预览响应
  const hasPreviewBtn = await page.evaluate(() => {
    const dlg = [...document.querySelectorAll('.jx-dialog, .el-dialog, [role="dialog"]')].find((d) => d.getClientRects().length && d.innerText.includes("合并采购"));
    if (!dlg) return false;
    return [...dlg.querySelectorAll("button")].some((b) => b.getClientRects().length && b.innerText.trim() === "预览采购单");
  });
  if (hasPreviewBtn) {
    await page.evaluate(() => { window.__fulfillObs.preview = null; });
    const previewClick = await clickDialogButton(page, "合并采购", "预览采购单");
    if (!previewClick.ok) return report("blocked", previewClick.reason);
    await page.waitForFunction(
      () => Boolean(window.__fulfillObs?.preview),
      undefined,
      { timeout: 15000 }
    ).catch(() => {});
  } else {
    const alreadyCaptured = await page.evaluate(() => Boolean(window.__fulfillObs?.preview));
    if (!alreadyCaptured) {
      return report("blocked", "「合并采购」弹窗中未找到「预览采购单」按钮，且未捕获到预览结果");
    }
  }

  const previewRes = await page.evaluate(() => window.__fulfillObs?.preview || null);
  if (!previewRes) {
    const toasts = await page.evaluate(() => [...document.querySelectorAll('.jx-message, .el-message')].map((m) => m.innerText.trim()));
    return report("blocked", `点击预览采购单后未收到预览结果${toasts.length ? "：" + toasts.join("；") : ""}`);
  }
  if (!previewRes.isOk) {
    if (previewRes.relateReadyToShipOpOrderItemIdAndPlatformOrderSnMap && Object.keys(previewRes.relateReadyToShipOpOrderItemIdAndPlatformOrderSnMap).length) {
      const recRes = await queryPurchaseRecords(page, config.orderSn);
      return report("already_ordered", "妙手预览提示订单已关联过采购单，跳过重复下单", { records: recRes.list || [] });
    }
    return report("blocked", `妙手 1688 采购单预览失败：${previewRes.reason || JSON.stringify(previewRes).slice(0, 240)}`);
  }

  const mergeEntries = Object.entries(previewRes.mergeKeyAndPreviewInfoMap || {});
  const badEntries = [];
  for (const [k, entry] of mergeEntries) {
    const flows = Object.values(entry.flowAndRetMap || {});
    if (!flows.some((f) => f && f.result === "success")) {
      badEntries.push(`${k}:${flows.map((f) => f?.reason || f?.result).join("/")}`);
    }
  }
  if (badEntries.length) {
    return report("blocked", `1688 采购预览未通过：${badEntries.join("；")}`);
  }

  const sumPaymentCny = Number(previewRes.previewSummaryInfo?.paymentAmount ?? 0);
  const shippingCny = Number(previewRes.previewSummaryInfo?.shippingAmount ?? 0);
  if (sumPaymentCny > Number(config.maxCostCny || 200)) {
    return report("blocked", `1688 预览含运费总价 ¥${sumPaymentCny} 超过上限 ¥${config.maxCostCny}`, {
      sumPaymentCny,
      shippingCny,
      items: resolvedLines,
    });
  }

  let estimatedProfitCny = null;
  if (config.escrowCny !== null && config.escrowCny !== undefined && config.minProfitCny !== null && config.minProfitCny !== undefined) {
    estimatedProfitCny = Number((Number(config.escrowCny) - sumPaymentCny - Number(config.forwarderFeeCny || 0)).toFixed(2));
    if (estimatedProfitCny < Number(config.minProfitCny)) {
      return report("blocked", `按 1688 预览实价算得预估利润 ¥${estimatedProfitCny} 低于下限 ¥${config.minProfitCny}`, {
        sumPaymentCny,
        shippingCny,
        estimatedProfitCny,
        items: resolvedLines,
      });
    }
  }

  const summaryData = {
    resellerAccountId: acc.resellerAccountId,
    accountName: acc.accountName,
    addressMatched: addrPick.selected,
    forwarderBound: Boolean(fwd),
    forwarder: sanitizeForwarder(fwd),
    sumPaymentCny,
    shippingCny,
    estimatedProfitCny,
    items: resolvedLines,
  };

  if (config.dryRun) {
    return report("preview_ok", "只读预览通过（未创建真实 1688 采购单）", summaryData);
  }

  // 5. 真实下单：只点击「下单付款」及二次确认框生成 1688 待付款单，绝不自动付款
  await page.evaluate(() => {
    window.__fulfillObs.create = null;
    window.__fulfillObs.createTaskInit = null;
    window.__fulfillObs.createTask = null;
    window.__fulfillObs.createTaskSns = [];
    window.__fulfillObs.payUrl = "";
  });
  const createClick = await clickDialogButton(page, "合并采购", "下单付款");
  if (!createClick.ok) return report("blocked", createClick.reason, summaryData);

  await page.waitForFunction(
    () => {
      const obs = window.__fulfillObs || {};
      if (obs.create || obs.createTaskInit || obs.createTask) return true;
      return [...document.querySelectorAll('.jx-message-box, .el-message-box, .jx-dialog, .el-dialog, [role="dialog"]')]
        .filter((d) => d.getClientRects().length)
        .some((d) => [...d.querySelectorAll("button")].some(
          (b) => b.getClientRects().length && ["检查无误，去付款", "确认下单"].includes((b.innerText || "").trim())
        ));
    },
    undefined,
    { timeout: 5000 }
  ).catch(() => {});

  const confirmClick = await page.evaluate(() => {
    const obs = window.__fulfillObs || {};
    if (obs.create || obs.createTaskInit || obs.createTask) {
      return { status: "already_started" };
    }
    const dlgs = [...document.querySelectorAll('.jx-message-box, .el-message-box, .jx-dialog, .el-dialog, [role="dialog"]')]
      .filter((d) => d.getClientRects().length);
    for (const d of dlgs) {
      const btn = [...d.querySelectorAll("button")].find(
        (b) => b.getClientRects().length && ["检查无误，去付款", "确认下单"].includes((b.innerText || "").trim())
      );
      if (btn) {
        if (btn.disabled || btn.classList.contains("is-disabled")) {
          return { status: "disabled", reason: `二次确认按钮「${(btn.innerText || "").trim()}」当前不可点击` };
        }
        btn.click();
        return { status: "clicked", text: (btn.innerText || "").trim() };
      }
    }
    const tips = [...document.querySelectorAll('.jx-message, .el-message, .jx-message-box, .el-message-box')]
      .filter((m) => m.getClientRects().length)
      .map((m) => (m.innerText || "").trim())
      .filter(Boolean);
    return { status: "missing", tips };
  });

  if (confirmClick.status === "disabled") {
    return report("blocked", confirmClick.reason, summaryData);
  }
  if (confirmClick.status === "missing") {
    const extra = confirmClick.tips?.length ? `：${confirmClick.tips.join("；").slice(0, 200)}` : "";
    return report("blocked", `点击下单付款后未弹出二次确认框且未触发建单请求${extra}`, summaryData);
  }
  orderSubmitAttempted = true;

  await page.waitForFunction(
    () => {
      const obs = window.__fulfillObs || {};
      if (obs.create) return true;
      const t = obs.createTask;
      return Boolean(t && (Number(t.progress) >= 100 || t.status === "finish" || t.isOk === false));
    },
    undefined,
    { timeout: 35000 }
  ).catch(() => {});

  const obsRes = await page.evaluate(() => {
    const obs = window.__fulfillObs || {};
    return {
      create: obs.create || null,
      createTaskInit: obs.createTaskInit || null,
      createTask: obs.createTask || null,
      createTaskSns: Array.isArray(obs.createTaskSns) ? obs.createTaskSns : [],
      payUrl: obs.payUrl || "",
    };
  });

  const create = obsRes.create;
  const createTask = obsRes.createTask;
  const createPayload = createTask || create || null;
  const timeoutIds = [
    ...new Set([
      ...(createTask?.timeoutSellerLoginIds || []),
      ...(create?.timeoutSellerLoginIds || []),
    ]),
  ];
  if (timeoutIds.length) {
    return report("needs_check", `1688 建单请求超时（供应商 ${timeoutIds.join(",")}），请先核查 1688 是否已成单`, summaryData);
  }

  let sns = [
    ...new Set(
      [
        ...(obsRes.createTaskSns || []),
        ...(createTask?.successPurchaseOrderSns || []),
        ...(create?.successPurchaseOrderSns || []),
      ]
        .map((s) => String(s || "").trim())
        .filter(Boolean)
    ),
  ];
  let payUrl = create?.payUrlInfo?.payUrl || createTask?.payUrlInfo?.payUrl || obsRes.payUrl || "";
  if (!sns.length) {
    if (obsRes.createTaskInit) {
      await page.waitForTimeout(1500);
    }
    const recRes = await queryPurchaseRecords(page, config.orderSn);
    const recs = recRes.list || [];
    if (recs.length) {
      sns = recs.map((r) => String(r.purchaseOrderSn || "")).filter(Boolean);
    }
  }

  const failMap = {
    ...(create?.failSellerLoginIdAndReasonMap || {}),
    ...(createTask?.failSellerLoginIdAndReasonMap || {}),
  };
  const errList = [
    ...(create?.cgClientApiRet?.errorList || []),
    ...(createTask?.cgClientApiRet?.errorList || []),
  ];
  const hasPurchaseErrors = Boolean(Object.keys(failMap).length || errList.length);
  if (!sns.length) {
    if (hasPurchaseErrors) {
      return report("blocked", `创建 1688 采购单失败：${JSON.stringify({ failMap, errList }).slice(0, 260)}`, summaryData);
    }
    if (createPayload?.isOk === false && createPayload?.reason) {
      return report("blocked", `创建 1688 采购单失败：${String(createPayload.reason).slice(0, 240)}`, summaryData);
    }
    if (!create && !obsRes.createTaskInit && !createTask) {
      return report("blocked", "未捕获到妙手 1688 建单请求（请检查二次确认或页面拦截提示）", summaryData);
    }
    return report("needs_check", "点击下单付款后未确认到 1688 单号，请人工核查妙手采购记录与 1688 后台", summaryData);
  }

  if (!payUrl && sns.length) {
    try {
      const pUrlRes = await apiGet(page, `/api/order/purchase/get1688CgOrderPayUrl?purchaseOrderSn=${encodeURIComponent(sns.join(","))}&opOrderPackageId=${encodeURIComponent(opOrderPackageId)}&platform=shopee&resellerAccountId=${encodeURIComponent(acc.resellerAccountId)}`);
      payUrl = pUrlRes.payUrl || "";
    } catch {}
  }

  return report("ordered", `已创建 1688 待付款单：${sns.join(", ")}`, {
    ...summaryData,
    purchaseOrderSns: sns,
    purchaseItemsUncertain: hasPurchaseErrors || createPayload?.isOk === false,
    payUrl,
  });
}

async function handleSyncPurchaseStatus(page) {
  try {
    await apiGet(page, "/api/order/purchase/triggerRsync1688CgSourceOrder");
  } catch {}
  const res = await queryPurchaseRecords(page, config.orderSn);
  if (res.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  if (res.result !== "success") {
    return report("retry", `查询妙手采购记录失败：${res.reason || res.message || ""}`);
  }
  const records = (res.list || []).map((row) => {
    const pkg0 = (row.packageList || row.purchaseOrderPackageList || [])[0] || {};
    return {
      purchaseOrderId: String(row.purchaseOrderId || row.id || ""),
      purchaseOrderSn: String(row.purchaseOrderSn || ""),
      purchaseOrderStatus: String(row.purchaseOrderStatus || ""),
      purchaseOrderPayment: row.purchaseOrderPayment ?? null,
      waybillCode: String(row.waybillCode || pkg0.waybillCode || ""),
      logisticsName: String(row.logisticsName || row.logisticsCompany || pkg0.logisticsName || ""),
    };
  });
  return report("ok", `已同步 ${records.length} 条采购记录`, { records });
}

async function handlePushForwarder(page) {
  const fwdRes = await apiForm(page, "/api/order/forwarder/getForwarderList", {});
  if (fwdRes.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const fwd = findMatchingForwarder(fwdRes.forwarderList, config.forwarderName);
  const fwdSummary = sanitizeForwarder(fwd);
  if (!fwd) {
    return report("waiting_forwarder", `妙手里尚未绑定「${config.forwarderName || "货代"}」，请先在「货代管理 → 添加货代」绑定后自动续跑`);
  }

  const pkgLookup = await searchPackageByOrderSn(page, config.orderSn);
  if (pkgLookup.__waitingLogin) return await reportWaitingLogin("妙手 ERP 登录态已失效");
  const pkg = pkgLookup.package;
  if (!pkg) return report("blocked", `妙手订单处理中未找到订单 ${config.orderSn}`);

  if (pkg.appPostForwarderStatus === "success") {
    return report("confirmed", "包裹已提交代打包推送给货代", { forwarder: fwdSummary });
  }

  if (config.dryRun) {
    return report("dry_run_ok", "只读检查通过：货代已绑定且包裹可推送", {
      forwarder: fwdSummary,
      appPostForwarderStatus: pkg.appPostForwarderStatus,
    });
  }

  if (pkgLookup.tab && pkgLookup.tab !== "waitProcess") {
    await ensureSession(page, pkgLookup.tab);
  }
  await installXhrObserver(page);
  const filtered = await filterUniqueOrderRow(page, config.orderSn);
  if (!filtered.ok) return report("blocked", filtered.reason);

  await dismissBlockingDialogs(page);
  const clicked = await page.evaluate(() => {
    const btns = [...document.querySelectorAll("button, a, span")].filter((el) => el.getClientRects().length && el.innerText.trim() === "提交代打包");
    if (btns.length !== 1) return false;
    btns[0].click();
    return true;
  });
  if (!clicked) return report("blocked", "未能在订单行唯一定位「提交代打包」按钮");
  await page.waitForTimeout(1500);

  // 若出现确认弹窗则点确定
  await page.evaluate(() => {
    const dlgs = [...document.querySelectorAll('.jx-dialog, .el-dialog, .jx-message-box, .el-message-box, [role="dialog"]')].filter((d) => d.getClientRects().length);
    for (const d of dlgs) {
      const btn = [...d.querySelectorAll("button")].find((b) => b.getClientRects().length && ["确定", "确认", "提交"].includes(b.innerText.trim()));
      if (btn) btn.click();
    }
  });
  await page.waitForTimeout(3000);

  const afterLookup = await searchPackageByOrderSn(page, config.orderSn);
  const afterStatus = afterLookup.package?.appPostForwarderStatus;
  if (afterStatus === "success") {
    return report("confirmed", `已成功提交代打包并推送给${fwdSummary.forwarderName || "货代"}`, { forwarder: fwdSummary });
  }
  return report("blocked", `提交代打包后回查状态为 ${afterStatus || "未知"}，请在妙手确认`, { forwarder: fwdSummary });
}

mainTask = await taskSpace("Miaoshou fulfillment " + config.action);
const page = mainTask.page("p1");

try {
  const loggedIn = await ensureSession(page);
  if (!loggedIn) {
    await reportWaitingLogin("妙手 ERP 登录态已失效");
  } else if (config.action === "keep_alive") {
    await handleKeepAlive(page);
  } else if (config.action === "check_session") {
    await handleCheckSession(page);
  } else if (config.action === "preview_or_create_1688") {
    await handlePreviewOrCreate(page);
  } else if (config.action === "sync_purchase_status") {
    await handleSyncPurchaseStatus(page);
  } else if (config.action === "push_forwarder") {
    await handlePushForwarder(page);
  } else {
    report("blocked", `未知浏览器动作：${config.action}`);
  }
} catch (err) {
  let failState = "retry";
  if (!config.dryRun && config.action === "preview_or_create_1688") {
    failState = orderSubmitAttempted ? "needs_check" : "blocked";
  }
  report(failState, String(err?.message || err || "妙手网页操作失败"));
} finally {
  await finishMainTask().catch(() => {});
}
