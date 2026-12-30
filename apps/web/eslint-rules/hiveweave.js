/**
 * Custom HiveWeave ESLint AST rules preventing recurring frontend regressions:
 *
 * 1. `hiveweave/ime-enter-guard` (commit a82b811, c3aaccf):
 *    Any `onKeyDown` handler on `<input>` / `<textarea>` that checks
 *    `key === "Enter"` MUST guard against CJK IME composition
 *    (`isImeComposing(...)`, `isComposing`, or `keyCode === 229`).
 *
 * 2. `hiveweave/no-invalid-tailwind-spacing` (commit 6b5e8b5):
 *    Tailwind v3 only defines `.5` fractional spacing for `0.5`, `1.5`, `2.5`, `3.5`.
 *    Writing `w-4.5` / `h-4.5` / `p-4.5` silently generates NO CSS rule, making
 *    icons collapse to 0px / invisible.
 *
 * 3. `hiveweave/no-unbound-phoenix-method` (commit 12e68e6):
 *    Phoenix `Channel` / `Socket` methods (`on`, `off`, `push`, `join`, `leave`)
 *    rely on `this`; extracting them via destructuring (`const { off } = ch`) or
 *    detached assignment (`const off = ch.off`) crashes with TypeError at runtime.
 *
 * 4. `hiveweave/no-low-contrast-text` (commit 47e11ba):
 *    Disallows translucent (`text-g-fg-<n>/<opacity>`) or `-vivid` (`text-g-red-vivid`)
 *    foreground/semantic body text tokens that fail WCAG AA contrast on light surfaces.
 */

const VALID_TW_FRACTIONS = new Set(["0.5", "1.5", "2.5", "3.5"]);
const TW_SPACING_FRACTION_RE =
  /(?:^|\s|["'`])(?:[a-z0-9_-]+:)*-?(?:w|h|size|min-w|max-w|min-h|max-h|p|px|py|pt|pr|pb|pl|m|mx|my|mt|mr|mb|ml|gap|gap-x|gap-y|space-x|space-y|top|right|bottom|left|inset|inset-x|inset-y)-(\d+\.\d+)(?=$|\s|["'`])/g;
const LOW_CONTRAST_TEXT_RE =
  /(?:^|\s|["'`])(?:[a-z0-9_-]+:)*(text-g-(?:fg|red|green|yellow|blue|purple|orange|accent)[a-z0-9-]*(?:\/\d+|-vivid))(?=$|\s|["'`])/g;

const PHOENIX_METHODS = new Set(["off", "on", "push", "join", "leave"]);

function walkAst(node, visit) {
  if (!node || typeof node !== "object") return;
  visit(node);
  for (const key of Object.keys(node)) {
    if (key === "parent") continue;
    const val = node[key];
    if (Array.isArray(val)) {
      for (const child of val) {
        if (child && typeof child.type === "string") {
          walkAst(child, visit);
        }
      }
    } else if (val && typeof val.type === "string") {
      walkAst(val, visit);
    }
  }
}

function checksEnterKey(node) {
  let found = false;
  walkAst(node, (n) => {
    if (found) return;
    if (
      n.type === "BinaryExpression" &&
      (n.operator === "===" || n.operator === "==")
    ) {
      const checkPair = (a, b) =>
        a.type === "MemberExpression" &&
        !a.computed &&
        a.property.type === "Identifier" &&
        a.property.name === "key" &&
        b.type === "Literal" &&
        b.value === "Enter";
      if (checkPair(n.left, n.right) || checkPair(n.right, n.left)) {
        found = true;
      }
    }
  });
  return found;
}

function hasImeGuard(node) {
  let guarded = false;
  walkAst(node, (n) => {
    if (guarded) return;
    // isImeComposing(...)
    if (
      n.type === "CallExpression" &&
      n.callee.type === "Identifier" &&
      n.callee.name === "isImeComposing"
    ) {
      guarded = true;
      return;
    }
    // *.isComposing or composingRef
    if (
      n.type === "MemberExpression" &&
      !n.computed &&
      n.property.type === "Identifier" &&
      n.property.name === "isComposing"
    ) {
      guarded = true;
      return;
    }
    // *.keyCode === 229
    if (
      n.type === "BinaryExpression" &&
      (n.operator === "===" || n.operator === "==") &&
      ((n.left.type === "MemberExpression" &&
        n.left.property.type === "Identifier" &&
        n.left.property.name === "keyCode" &&
        n.right.type === "Literal" &&
        n.right.value === 229) ||
        (n.right.type === "MemberExpression" &&
          n.right.property.type === "Identifier" &&
          n.right.property.name === "keyCode" &&
          n.left.type === "Literal" &&
          n.left.value === 229))
    ) {
      guarded = true;
    }
  });
  return guarded;
}

function collectInvalidTailwindClasses(text) {
  const bad = [];
  TW_SPACING_FRACTION_RE.lastIndex = 0;
  let m;
  while ((m = TW_SPACING_FRACTION_RE.exec(text)) !== null) {
    const frac = m[1];
    if (!VALID_TW_FRACTIONS.has(frac)) {
      bad.push(m[0].trim());
    }
  }
  return bad;
}

function collectLowContrastTextClasses(text) {
  const bad = [];
  LOW_CONTRAST_TEXT_RE.lastIndex = 0;
  let m;
  while ((m = LOW_CONTRAST_TEXT_RE.exec(text)) !== null) {
    bad.push(m[1]);
  }
  return bad;
}

function walkClassNameAttr(attr, checkStringNode) {
  function inspectExpr(node) {
    if (!node) return;
    if (node.type === "Literal" && typeof node.value === "string") {
      checkStringNode(node, node.value);
    } else if (node.type === "TemplateLiteral") {
      for (const q of node.quasis) {
        checkStringNode(q, q.value.raw);
      }
      for (const e of node.expressions) {
        inspectExpr(e);
      }
    } else if (node.type === "ConditionalExpression") {
      inspectExpr(node.consequent);
      inspectExpr(node.alternate);
    } else if (node.type === "LogicalExpression") {
      inspectExpr(node.left);
      inspectExpr(node.right);
    } else if (node.type === "CallExpression") {
      for (const arg of node.arguments) {
        inspectExpr(arg);
      }
    } else if (node.type === "ArrayExpression") {
      for (const el of node.elements) {
        inspectExpr(el);
      }
    } else if (node.type === "ObjectExpression") {
      for (const prop of node.properties) {
        if (
          prop.type === "Property" &&
          prop.key.type === "Literal" &&
          typeof prop.key.value === "string"
        ) {
          checkStringNode(prop.key, prop.key.value);
        }
      }
    }
  }
  if (
    attr.name.type !== "JSXIdentifier" ||
    attr.name.name !== "className" ||
    !attr.value
  ) {
    return;
  }
  if (attr.value.type === "Literal" && typeof attr.value.value === "string") {
    checkStringNode(attr.value, attr.value.value);
  } else if (attr.value.type === "JSXExpressionContainer") {
    inspectExpr(attr.value.expression);
  }
}

export const hiveweavePlugin = {
  rules: {
    "ime-enter-guard": {
      meta: {
        type: "problem",
        docs: {
          description:
            "Require IME composition guard when handling Enter in input/textarea onKeyDown (commit a82b811).",
        },
        schema: [],
        messages: {
          missingImeGuard:
            "Enter key handler on <{{tag}}> must guard against CJK IME composition (use isImeComposing(e) from '@/lib/ime').",
        },
      },
      create(context) {
        return {
          JSXOpeningElement(opening) {
            if (opening.name.type !== "JSXIdentifier") return;
            const tag = opening.name.name;
            if (tag !== "input" && tag !== "textarea") return;

            for (const attr of opening.attributes) {
              if (
                attr.type !== "JSXAttribute" ||
                attr.name.type !== "JSXIdentifier" ||
                attr.name.name !== "onKeyDown" ||
                !attr.value ||
                attr.value.type !== "JSXExpressionContainer"
              ) {
                continue;
              }
              const expr = attr.value.expression;
              if (
                expr.type === "ArrowFunctionExpression" ||
                expr.type === "FunctionExpression"
              ) {
                if (checksEnterKey(expr) && !hasImeGuard(expr)) {
                  context.report({
                    node: attr,
                    messageId: "missingImeGuard",
                    data: { tag },
                  });
                }
              }
            }
          },
        };
      },
    },

    "no-invalid-tailwind-spacing": {
      meta: {
        type: "problem",
        docs: {
          description:
            "Disallow non-existent Tailwind v3 fractional spacing classes such as w-4.5 / h-4.5 (commit 6b5e8b5).",
        },
        schema: [],
        messages: {
          invalidClass:
            "Tailwind v3 does not define fractional spacing class '{{cls}}' (only .5 for 0.5/1.5/2.5/3.5 exists); use standard scale or arbitrary value like w-[18px].",
        },
      },
      create(context) {
        function checkStringNode(node, text) {
          for (const cls of collectInvalidTailwindClasses(text)) {
            context.report({
              node,
              messageId: "invalidClass",
              data: { cls },
            });
          }
        }
        function inspectExpr(node) {
          if (!node) return;
          if (node.type === "Literal" && typeof node.value === "string") {
            checkStringNode(node, node.value);
          } else if (node.type === "TemplateLiteral") {
            for (const q of node.quasis) {
              checkStringNode(q, q.value.raw);
            }
            for (const e of node.expressions) {
              inspectExpr(e);
            }
          } else if (node.type === "ConditionalExpression") {
            inspectExpr(node.consequent);
            inspectExpr(node.alternate);
          } else if (node.type === "LogicalExpression") {
            inspectExpr(node.left);
            inspectExpr(node.right);
          } else if (node.type === "CallExpression") {
            for (const arg of node.arguments) {
              inspectExpr(arg);
            }
          } else if (node.type === "ArrayExpression") {
            for (const el of node.elements) {
              inspectExpr(el);
            }
          } else if (node.type === "ObjectExpression") {
            for (const prop of node.properties) {
              if (prop.type === "Property" && prop.key.type === "Literal" && typeof prop.key.value === "string") {
                checkStringNode(prop.key, prop.key.value);
              }
            }
          }
        }
        return {
          JSXAttribute(attr) {
            if (
              attr.name.type !== "JSXIdentifier" ||
              attr.name.name !== "className" ||
              !attr.value
            ) {
              return;
            }
            if (attr.value.type === "Literal" && typeof attr.value.value === "string") {
              checkStringNode(attr.value, attr.value.value);
            } else if (attr.value.type === "JSXExpressionContainer") {
              inspectExpr(attr.value.expression);
            }
          },
        };
      },
    },

    "no-unbound-phoenix-method": {
      meta: {
        type: "problem",
        docs: {
          description:
            "Disallow detaching Phoenix channel/socket methods (off/on/push/join/leave) without binding `this` (commit 12e68e6).",
        },
        schema: [],
        messages: {
          unboundMethod:
            "Do not detach Phoenix method '{{name}}' without binding `this` — call `channel.{{name}}(...)` directly or bind it (commit 12e68e6).",
        },
      },
      create(context) {
        function looksLikeChannelExpr(node) {
          if (!node) return false;
          if (node.type === "Identifier") {
            return /channel|socket|ch$/i.test(node.name);
          }
          if (node.type === "MemberExpression" && node.property.type === "Identifier") {
            return /channel|socket/i.test(node.property.name);
          }
          return false;
        }
        return {
          VariableDeclarator(decl) {
            if (!decl.init) return;
            // const { off } = channel
            if (
              decl.id.type === "ObjectPattern" &&
              looksLikeChannelExpr(decl.init)
            ) {
              for (const prop of decl.id.properties) {
                if (
                  prop.type === "Property" &&
                  prop.key.type === "Identifier" &&
                  PHOENIX_METHODS.has(prop.key.name)
                ) {
                  context.report({
                    node: prop,
                    messageId: "unboundMethod",
                    data: { name: prop.key.name },
                  });
                }
              }
            }
            // const off = channel.off
            if (
              decl.init.type === "MemberExpression" &&
              !decl.init.computed &&
              decl.init.property.type === "Identifier" &&
              PHOENIX_METHODS.has(decl.init.property.name) &&
              looksLikeChannelExpr(decl.init.object)
            ) {
              context.report({
                node: decl.init,
                messageId: "unboundMethod",
                data: { name: decl.init.property.name },
              });
            }
          },
        };
      },
    },

    "no-low-contrast-text": {
      meta: {
        type: "problem",
        docs: {
          description:
            "Disallow translucent or -vivid body/semantic text-g-* classes that regress WCAG AA contrast (commit 47e11ba).",
        },
        schema: [],
        messages: {
          lowContrast:
            "Avoid low-contrast text token '{{cls}}' (fails WCAG AA on light surfaces; use solid opaque g-fg-* or semantic g-red/g-green/g-yellow tokens, commit 47e11ba).",
        },
      },
      create(context) {
        function checkStringNode(node, text) {
          for (const cls of collectLowContrastTextClasses(text)) {
            context.report({
              node,
              messageId: "lowContrast",
              data: { cls },
            });
          }
        }
        return {
          JSXAttribute(attr) {
            walkClassNameAttr(attr, checkStringNode);
          },
        };
      },
    },
  },
};
