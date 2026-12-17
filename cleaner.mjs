/**
 * WeChat Moments self-album batch cleaner — orchestrator for DSH `cua_run_code`.
 *
 * Scope: only the WeChatAppEx "朋友圈 / 我的朋友圈 / 相册" window of the
 * currently signed-in WeChat account. It never opens the main Weixin friends
 * feed, never types messages, and only clicks "删除" after checking that a
 * 495x299 confirmation dialog is really present.
 *
 * How it works
 * ------------
 * 1. `vision_ops.py` classifies the current screenshot and reads the left-hand
 *    time column. Year rows such as "2018年" are separators (no content), and
 *    the first date band "今天" belongs to the camera compose block. The next
 *    date band names the topmost own Moment; same-day follow-up posts share
 *    that date, so after each deletion the topmost remaining post is handled.
 * 2. Open that post with a real click, wait until the detail page has been
 *    stable for >= 1.2 s, and locate the blue trash-can to the right of the
 *    timestamp using shape matching (not colour alone — account names in the
 *    timestamp are blue links too).
 * 3. Click the trash can, verify the "删除该朋友圈?" dialog window, click the
 *    red "删除" button, wait for the album list to come back.
 * 4. Blank/unavailable detail pages (no verified trash glyph) are abandoned
 *    with the top-left back arrow and recorded in `stats.unavailable`.
 *
 * Requirements: DSH Computer Use with "允许请求使用系统鼠标和键盘" turned on;
 * Node available automatically inside cua_run_code; Python 3 + Pillow + NumPy.
 *
 * Usage from cua_run_code:
 *   const { createMomentsCleaner } = await import(
 *     'file:///E:/DS/wechat-moments-cleaner/cleaner.mjs');
 *   const cleaner = await createMomentsCleaner(cua, { pythonPath: 'python' });
 *   if (await cleaner.needScrollToTop()) await cleaner.scrollToTop();
 *   inspect(await cleaner.run({ max: 10, log: inspect }));
 */

import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const VISION = path.join(HERE, 'vision_ops.py');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Resolve the Python executable: explicit option > env var > PATH lookup. */
function pythonFor(options = {}) {
  return options.pythonPath || process.env.DSH_MOMENTS_PYTHON || 'python';
}

export async function createMomentsCleaner(cua, options = {}) {
  if (!cua || typeof cua.listApps !== 'function') {
    throw new Error('cua object is required — call this inside DSH cua_run_code');
  }
  const caps = await cua.getCapabilities();
  if (!caps.systemInput) {
    throw new Error('Enable Computer Use → Allow requests to use the system mouse and keyboard first');
  }
  const apps = await cua.listApps();
  const exe = apps.find((a) => a.displayName === 'WeChatAppEx');
  const main = apps.find((a) => a.displayName === 'Weixin');
  if (!exe || !main) throw new Error('WeChat / WeChatAppEx is not running');
  const app = await cua.getApp(exe.id);
  const wx = await cua.getApp(main.id);
  const wins = await app.getWindows();
  const info = wins.find((w) => w.title === '微信') || wins[0];
  if (!info) throw new Error('No WeChat Moments window is open');
  const win = await app.getWindow(info.windowId);
  return new MomentsCleaner(cua, app, wx, win, options);
}

export class MomentsCleaner {
  constructor(cua, app, wx, win, options = {}) {
    this.cua = cua;
    this.app = app;
    this.wx = wx;
    this.win = win;
    this.python = pythonFor(options);
    this.visionScript = options.visionScript || VISION;
    this.stats = { deleted: 0, unavailable: 0, cycles: 0 };
  }

  /** Run the pixel-analysis helper on a cua screenshot object. */
  analyze(shot) {
    const txt = execFileSync(this.python, [this.visionScript, shot.path], {
      encoding: 'utf8',
      maxBuffer: 1024 * 1024,
    });
    return JSON.parse(txt.trim());
  }

  async shot() {
    return await this.win.getScreenshot();
  }

  /** Real mouse click (requires the foreground Moments window). */
  async click(pt) {
    return await this.win.click(pt, { useSystemInput: true });
  }

  /** Find the confirmation dialog (main Weixin window is 1324x962; dialog 495x299). */
  async findDialog(timeoutMs = 4500) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const ws = await this.wx.getWindows();
      const other = ws.find((w) => w.bounds && w.bounds.width === 495 && w.bounds.height === 299);
      if (other) return await this.wx.getWindow(other.windowId);
      await sleep(250);
    }
    return null;
  }

  async waitForList(timeoutMs = 8000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const s = await this.shot();
      const info = this.analyze(s);
      if (info.state.startsWith('list')) return { shot: s, info };
      await sleep(300);
    }
    return null;
  }

  /** Scroll to the top of the album using real wheel events. */
  async scrollToTop() {
    let prev = (await this.shot()).attachmentId;
    let same = 0;
    for (let i = 0; i < 150 && same < 3; i++) {
      await this.win.scroll({ x: 500, y: 600, deltaLinesX: 0, deltaLinesY: 10 });
      await sleep(180);
      const s = await this.shot();
      if (s.attachmentId === prev) same++;
      else { same = 0; prev = s.attachmentId; }
    }
  }

  /**
   * Click points inside the topmost post. The first points come from the
   * detected date band; the fixed points below are fallbacks for the two
   * observed layouts (cover list and compact "相册" list).
   */
  candidatePoints(info) {
    const pts = [];
    if (info.top_date) {
      const cy = info.top_date.center_y;
      pts.push([300, cy + 10], [280, cy + 10], [400, cy + 10], [300, cy + 20]);
    }
    if (info.state === 'list_cover') {
      pts.push([300, 885], [400, 885], [300, 1020], [400, 1020],
        [300, 940], [400, 940], [300, 980], [400, 980]);
    } else {
      pts.push([280, 448], [400, 448], [280, 560], [400, 560],
        [280, 620], [400, 620]);
    }
    const seen = new Set();
    return pts.filter((p) => {
      const k = p.join(',');
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
  }

  /**
   * Delete the post currently displayed on the detail page.
   * Returns { ok: true } after the list is back, or { ok: false, reason }.
   */
  async deleteFromDetail(shot, info) {
    // Let the detail page finish transition before sending the trash click.
    await sleep(500);
    let dlg = null;
    for (let attempt = 0; attempt < 3 && !dlg; attempt++) {
      const fresh = this.analyze(await this.shot());
      if (fresh.state !== 'detail' || !fresh.trash) {
        return { ok: false, reason: 'detail no longer has a verified trash icon' };
      }
      await this.click([fresh.trash.x, fresh.trash.y]);
      dlg = await this.findDialog();
      if (!dlg) await sleep(700);
    }
    if (!dlg) return { ok: false, reason: 'delete confirmation dialog did not appear' };

    const ds = await dlg.getScreenshot();
    if (ds.width !== 495 || ds.height !== 299) {
      return { ok: false, reason: 'unexpected dialog size' };
    }
    await dlg.click([158, 188]); // red "删除" button in the 495x299 dialog

    const back = await this.waitForList(8000);
    if (!back) return { ok: false, reason: 'album list did not return after confirm' };
    this.stats.deleted++;
    return { ok: true, info: back.info };
  }

  /** Detail page is blank or the Moment is unavailable: use top-left back arrow. */
  async backFromUnavailable() {
    await this.click([52, 105]);
    await sleep(1000);
    this.stats.unavailable++;
  }

  /**
   * Open the topmost post from a list screenshot. Polls until the detail
   * page has been stable for >=1.2 s so partially rendered Blue-account-name
   * links cannot be mistaken for the trash can.
   */
  async openTop(info) {
    for (const pt of this.candidatePoints(info)) {
      await this.click(pt);
      let detailFrames = 0;
      for (let poll = 0; poll < 28; poll++) {
        await sleep(400);
        const s = await this.shot();
        const j = this.analyze(s);
        if (j.state === 'detail') {
          detailFrames++;
          if (detailFrames >= 3 && j.trash) return { kind: 'detail', shot: s, info: j };
          if (detailFrames >= 10 && !j.trash) return { kind: 'unavailable', shot: s, info: j };
        } else if (j.state.startsWith('list')) {
          detailFrames = 0;
        }
      }
    }
    return { kind: 'miss' };
  }

  /** Delete up to `max` own Moments; returns stats and the final screen info. */
  async run({ max = Infinity, log = () => {} } = {}) {
    for (let n = 0; n < max; n++) {
      this.stats.cycles++;
      const s = await this.shot();
      let info = this.analyze(s);

      if (info.state === 'detail') {
        if (info.trash) {
          const r = await this.deleteFromDetail(s, info);
          log({ cycle: n, ...r });
          if (r.ok) continue;
          return { ...this.stats, done: false, reason: r.reason, info };
        }
        await this.backFromUnavailable();
        log({ cycle: n, unavailable: true });
        return { ...this.stats, done: false, reason: 'detail page unavailable; returned to album', info };
      }

      if (info.state.startsWith('list') && info.no_post_visible) {
        return { ...this.stats, done: true, info };
      }

      const opened = await this.openTop(info);
      if (opened.kind === 'detail') {
        const r = await this.deleteFromDetail(opened.shot, opened.info);
        log({ cycle: n, ...r });
        if (r.ok) continue;
        return { ...this.stats, done: false, reason: r.reason, info: opened.info };
      }
      if (opened.kind === 'unavailable') {
        await this.backFromUnavailable();
        log({ cycle: n, unavailable: true });
        // After going back, the same unavailable post is still at the top.
        // Stop instead of re-clicking it forever; the caller can scroll past
        // it manually and call run() again.
        return { ...this.stats, done: false, reason: 'detail page unavailable; returned to album', info: opened.info };
      }
      info = this.analyze(await this.shot());
      log({ cycle: n, stopped: true, info });
      return { ...this.stats, done: false, reason: 'no clickable post found', info };
    }
    const last = await this.shot();
    return { ...this.stats, done: false, info: this.analyze(last) };
  }
}

export async function quickRun(cua, options = {}) {
  const cleaner = await createMomentsCleaner(cua, options);
  return await cleaner.run(options);
}
