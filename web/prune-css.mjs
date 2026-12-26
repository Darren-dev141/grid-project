import postcss from "postcss";
import selectorParser from "postcss-selector-parser";

const parser = selectorParser();

// True when the selector can only match an element carrying a class no page uses.
// Classes inside :not(), :is(), :where() or :has() are not requirements, so they are ignored.
function needsUnusedClass(selector, used) {
  let unused = false;
  parser.astSync(selector).walkClasses((node) => {
    for (let p = node.parent; p; p = p.parent) if (p.type === "pseudo") return;
    if (!used.has(node.value)) unused = true;
  });
  return unused;
}

// Drop rules for classes absent from `used`. Selectors without a class, custom properties,
// @property, layer order and referenced @keyframes stay. Each selector in a list is judged
// alone: tokens ship as ":root, .xabc { --token: ... }" and must survive an unused .xabc.
export function pruneCss(css, used) {
  const root = postcss.parse(css);
  root.walkRules((rule) => {
    if (rule.parent.type === "atrule" && /keyframes$/i.test(rule.parent.name)) return;
    const kept = rule.selectors.filter((s) => !needsUnusedClass(s, used));
    if (!kept.length) rule.remove();
    else if (kept.length < rule.selectors.length) rule.selectors = kept;
  });
  const rest = root.clone();
  rest.walkAtRules(/keyframes$/i, (at) => at.remove());
  const text = rest.toString();
  root.walkAtRules(/keyframes$/i, (at) => {
    if (!text.includes(at.params.trim())) at.remove();
  });
  // Innermost first, so a wrapper emptied by its children goes too. "@layer a, b;" has no nodes.
  const wrappers = [];
  root.walkAtRules((at) => wrappers.push(at));
  for (const at of wrappers.reverse()) if (at.nodes && !at.nodes.length) at.remove();
  root.walkComments((c) => c.remove());
  return root.toString();
}
