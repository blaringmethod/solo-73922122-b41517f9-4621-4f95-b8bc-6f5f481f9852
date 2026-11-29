/* 网页端到端：真实 Chromium 操作计时页里的冲洗排单。
 * 重点验证「入盘推迟后的重排」：登记一个晚于原排单的实际入盘秒数，
 * 页面应固定该条在两盘的占用，并给其余未入盘试条重排。
 *
 * 依赖（沙箱无系统浏览器时）：
 *   npm i playwright-core && npx playwright-core install chromium
 *   缺系统库时把 bookworm 依赖包解包到本地，用 LD_LIBRARY_PATH 指过去。
 * 运行：
 *   BASE=http://127.0.0.1:8000 node scripts/web_e2e_playwright.js
 */
const { chromium } = require("playwright-core");

const BASE = process.env.BASE || "http://127.0.0.1:8011";
const SHELL =
  process.env.HOME +
  "/.cache/ms-playwright/chromium_headless_shell-1148/chrome-linux/headless_shell";

const results = [];
function check(name, cond, detail = "") {
  results.push({ name, ok: !!cond, detail });
  console.log(`  [${cond ? "PASS" : "FAIL"}] ${name}${detail ? " — " + detail : ""}`);
}

async function fillAddStrip(page, spec) {
  await page.fill("#dev-label", spec.label);
  await page.fill("#dev-dev-sec", String(spec.dev));
  await page.fill("#dev-stop-sec", String(spec.stop));
  await page.fill("#dev-earliest", String(spec.earliest));
  await page.fill("#dev-latest", String(spec.latest));
  await page.click("#dev-add");
  await page.waitForFunction(
    (label) =>
      [...document.querySelectorAll("#dev-rows tr td:first-child")].some(
        (td) => td.textContent === label
      ),
    spec.label
  );
}

async function rowOf(page, label) {
  const idx = await page.evaluate((lb) => {
    const rows = [...document.querySelectorAll("#dev-rows tr")];
    return rows.findIndex((r) => r.querySelector("td").textContent === lb);
  }, label);
  if (idx < 0) throw new Error("row not found: " + label);
  return page.locator("#dev-rows tr").nth(idx);
}

async function rowTimes(page, label) {
  return page.evaluate((lb) => {
    const rows = [...document.querySelectorAll("#dev-rows tr")];
    const tr = rows.find((r) => r.querySelector("td").textContent === lb);
    const tds = [...tr.querySelectorAll("td")];
    return { enter: tds[3].textContent, swap: tds[4].textContent, leave: tds[5].textContent };
  }, label);
}

(async () => {
  const browser = await chromium.launch({
    executablePath: SHELL,
    headless: true,
    args: ["--no-sandbox", "--disable-gpu"],
  });
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => {
    if (m.type() === "error") errors.push(m.text());
  });

  await page.goto(BASE + "/", { waitUntil: "networkidle" });

  console.log("== 1. 开晒设置后出现冲洗排单卡片 ==");
  await page.fill("#cell-count", "3");
  await page.click("#build-form");
  await page.click("#save-strip");
  await page.waitForSelector("#develop-view:not(.hidden)");
  check("排单卡片显示", await page.isVisible("#develop-view"));

  console.log("== 2. 网页录入 3 条试条 ==");
  const specs = [
    { label: "A", dev: 5, stop: 2, earliest: 0, latest: 50 },
    { label: "B", dev: 3, stop: 4, earliest: 0, latest: 50 },
    { label: "C", dev: 2, stop: 6, earliest: 0, latest: 30 },
  ];
  for (const s of specs) await fillAddStrip(page, s);
  const rowCount = await page.locator("#dev-rows tr").count();
  check("表格出现 3 条试条", rowCount === 3, `rows=${rowCount}`);

  // 校验类错误也走网页
  await page.fill("#dev-label", "BAD");
  await page.fill("#dev-dev-sec", "0");
  await page.click("#dev-add");
  await page.waitForFunction(
    () => document.querySelector("#dev-form-msg").textContent.length > 0
  );
  const formMsg = await page.textContent("#dev-form-msg");
  check("非正整数时长被前端拦下", /正整数/.test(formMsg), formMsg);

  console.log("== 3. 当前秒 0 重排，页面显示入/换/离时刻 ==");
  await page.fill("#dev-current", "0");
  await page.click("#dev-replan");
  await page.waitForFunction(() => {
    const tds = document.querySelectorAll("#dev-rows tr td:nth-child(4)");
    return tds.length === 3 && [...tds].every((td) => td.textContent !== "—");
  });
  const summary0 = await page.textContent("#dev-summary");
  check("汇总显示整批结束于第 15 秒", /结束于第 15 秒/.test(summary0), summary0.trim());
  const beforeA = await rowTimes(page, "A");
  check("初始排单 A 拿到入盘时刻", beforeA.enter !== "—" && Number(beforeA.enter) >= 0,
    JSON.stringify(beforeA));
  const delayedEnter = String(Number(beforeA.enter) + 3); // 比原排单晚 3 秒

  console.log("== 4. 模拟入盘推迟：A 实际比原排单晚 3 秒才登记 ==");
  page.once("dialog", async (dialog) => {
    check("弹出实际入盘秒数输入框", dialog.type() === "prompt");
    await dialog.accept(delayedEnter);
  });
  const rowA = await rowOf(page, "A");
  await rowA.getByRole("button", { name: "登记入盘" }).click();

  // A 行变为已登记，占用被实际入盘时刻固定
  await page.waitForFunction(() => {
    const rows = [...document.querySelectorAll("#dev-rows tr")];
    const tr = rows.find((r) => r.querySelector("td").textContent === "A");
    return tr && tr.classList.contains("registered");
  });
  const afterA = await rowTimes(page, "A");
  const expSwap = String(Number(delayedEnter) + 5);   // 显影 5 秒
  const expLeave = String(Number(delayedEnter) + 7);  // 显影 5 + 停显 2
  check(
    `A 占用按实际入盘 ${delayedEnter} 秒固定（入${delayedEnter}/换${expSwap}/离${expLeave}）`,
    afterA.enter === delayedEnter && afterA.swap === expSwap && afterA.leave === expLeave,
    JSON.stringify(afterA)
  );
  const badge = await rowA.locator(".badge").textContent();
  check("A 显示已登记徽标", new RegExp(`已登记.*第 ${delayedEnter} 秒`).test(badge), badge);

  // B/C 被重排：时刻不再是旧值，且不早于第 3 秒
  const afterB = await rowTimes(page, "B");
  const afterC = await rowTimes(page, "C");
  check(
    "B 重排且入盘不早于第 3 秒",
    afterB.enter !== "—" && Number(afterB.enter) >= 3,
    JSON.stringify(afterB)
  );
  check(
    "C 重排且入盘不早于第 3 秒、离盘不晚于 30",
    afterC.enter !== "—" && Number(afterC.enter) >= 3 && Number(afterC.leave) <= 30,
    JSON.stringify(afterC)
  );
  const summary1 = await page.textContent("#dev-summary");
  check("汇总更新为已登记 1 条、待排 2 条", /已登记 1 条/.test(summary1) && /待排 2 条/.test(summary1), summary1.trim());

  // 两盘互斥的网页侧核对（含已登记 A 的固定占用）
  const conflictFree = await page.evaluate(() => {
    const rows = [...document.querySelectorAll("#dev-rows tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => td.textContent)
    );
    const dev = rows.map((r) => [Number(r[3]), Number(r[4])]).sort((a, b) => a[0] - b[0]);
    const stop = rows.map((r) => [Number(r[4]), Number(r[5])]).sort((a, b) => a[0] - b[0]);
    const ok = (iv) => iv.every(([s, e], i) => i === 0 || iv[i - 1][1] <= s);
    return ok(dev) && ok(stop);
  });
  check("页面表格中两盘占用各自互不重叠", conflictFree);

  console.log("== 5. 刷新页面后接着排这一批 ==");
  await page.reload({ waitUntil: "networkidle" });
  await page.waitForSelector("#develop-view:not(.hidden)");
  const reA = await rowTimes(page, "A");
  check("刷新后 A 的登记时刻仍在",
    reA.enter === afterA.enter && reA.swap === afterA.swap && reA.leave === afterA.leave,
    JSON.stringify(reA));
  const reB = await rowTimes(page, "B");
  check("刷新后 B 的重排时刻仍在", reB.enter === afterB.enter && reB.leave === afterB.leave,
    JSON.stringify(reB));
  // 刷新后继续操作：推进当前秒再重排
  await page.fill("#dev-current", "4");
  await page.click("#dev-replan");
  await page.waitForFunction(
    (n) => document.querySelector("#dev-summary").textContent.includes(n),
    "待排 2 条"
  );
  const reB2 = await rowTimes(page, "B");
  check("刷新后可继续重排，B 入盘不早于第 4 秒", Number(reB2.enter) >= 4, JSON.stringify(reB2));

  console.log("== 6. 网页上触发无解提示 ==");
  await page.fill("#dev-current", "28");
  await page.click("#dev-replan");
  await page.waitForSelector("#dev-banner.due:not(.hidden)");
  const banner = await page.textContent("#dev-banner");
  check("显示无解横幅并说明撤下旧排单、保留登记", /无解/.test(banner) && /保留/.test(banner), banner.trim().slice(0, 40));
  const cUnscheduled = await page.evaluate(() => {
    const rows = [...document.querySelectorAll("#dev-rows tr")];
    const tr = rows.find((r) => r.querySelector("td").textContent === "C");
    return tr.querySelector("td:nth-child(4)").textContent === "—";
  });
  check("未入盘的 C 时刻撤下显示 —", cUnscheduled);
  const aStill = await rowTimes(page, "A");
  check("已登记 A 的时刻保留", aStill.enter === delayedEnter, JSON.stringify(aStill));

  check("全程无页面 JS 错误", errors.length === 0, errors.join(" | "));

  await browser.close();
  const failed = results.filter((r) => !r.ok);
  console.log("\n" + (failed.length === 0 ? "网页用例全部通过 ✅" : `存在失败 ❌ (${failed.length})`));
  process.exit(failed.length === 0 ? 0 : 1);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
