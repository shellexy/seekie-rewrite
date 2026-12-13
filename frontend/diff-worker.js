/* Diff Web Worker：在后台线程用 diff-match-patch 计算语义差异，
   避免 30k 长文本对比阻塞主线程。流式生成期间不调用本 Worker，
   仅在用户点击「对比差异」后按需计算（见 app.js）。 */

// 通过 importScripts 加载 vendored 的 diff-match-patch（CommonJS 版），
// 用 module shim 接住其 module.exports 导出。
// 注意：库文件在全局作用域以 var 声明 DIFF_DELETE / DIFF_INSERT，
// 因此这里不要用 let/const 再声明同名变量（会冲突抛 SyntaxError）。
let DmpClass = null;
let opDelete = -1;
let opInsert = 1;

function loadDmp() {
  if (DmpClass) return DmpClass;
  self.module = { exports: {} };
  importScripts("vendor/diff-match-patch.js");
  const exp = self.module.exports;
  DmpClass = exp.diff_match_patch || exp;
  if (typeof exp.DIFF_DELETE === "number") opDelete = exp.DIFF_DELETE;
  if (typeof exp.DIFF_INSERT === "number") opInsert = exp.DIFF_INSERT;
  return DmpClass;
}

self.onmessage = function (e) {
  const { id, oldText, newText } = e.data || {};
  try {
    const Cls = loadDmp();
    const dmp = new Cls();
    dmp.Diff_Timeout = 10; // 长文本给足计算时间（在 Worker 内，不卡 UI）
    const diffs = dmp.diff_main(oldText, newText, true);
    // 注意：本库的 diff_cleanupSemantic 原地修改数组并返回 undefined，
    // 因此不要写成 const diffs = dmp.diff_cleanupSemantic(...)。
    dmp.diff_cleanupSemantic(diffs);
    dmp.diff_cleanupMerge(diffs);

    let added = 0;
    let deleted = 0;
    const segments = diffs.map(function ([op, text]) {
      if (op === opInsert) added += text.length;
      else if (op === opDelete) deleted += text.length;
      return [op, text];
    });
    self.postMessage({ id: id, segments: segments, added: added, deleted: deleted });
  } catch (err) {
    self.postMessage({ id: id, error: String((err && err.message) || err) });
  }
};
