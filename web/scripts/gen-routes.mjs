import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import ts from "typescript";
const paths = new Set();
// Two features declaring the same route would silently shadow one another: the router takes
// the first. Fail the build instead and name both.
const declared = new Map();
for (const directory of readdirSync("src/features", {
  withFileTypes: true,
}).filter((x) => x.isDirectory())) {
  const file = `src/features/${directory.name}/feature.tsx`;
  let source;
  try {
    source = readFileSync(file, "utf8");
  } catch {
    continue;
  }
  const ast = ts.createSourceFile(
    file,
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  function owner(node) {
    for (let parent = node.parent; parent; parent = parent.parent)
      if (
        (ts.isPropertyAssignment(parent) || ts.isVariableDeclaration(parent)) &&
        parent.name.getText(ast) !== "path"
      )
        return parent.name.getText(ast);
  }
  function visit(node) {
    if (
      ts.isPropertyAssignment(node) &&
      node.name.getText(ast) === "path" &&
      ts.isStringLiteral(node.initializer)
    ) {
      paths.add(node.initializer.text);
      if (owner(node) === "routes")
        declared.set(node.initializer.text, [
          ...(declared.get(node.initializer.text) ?? []),
          file,
        ]);
    }
    ts.forEachChild(node, visit);
  }
  visit(ast);
}
const clashes = [...declared].filter(([, files]) => files.length > 1);
if (clashes.length) {
  for (const [path, files] of clashes)
    console.error(`Route ${path} is declared more than once: ${files.join(", ")}`);
  process.exit(1);
}
const sorted = [...paths].sort();
const output = `// Generated from feature descriptors by pnpm gen:routes. Do not edit.
import {createRoute, type AnyRoute, type RouteComponent} from '@tanstack/react-router';
export type FeaturePath = ${sorted.map((p) => JSON.stringify(p)).join(" | ")};
export function createFeatureRoutes<TRoot extends AnyRoute>(root: TRoot, component: (path:FeaturePath)=>RouteComponent) {
 return [
${sorted.map((p) => `  createRoute({getParentRoute:()=>root,path:${JSON.stringify(p)},component:component(${JSON.stringify(p)})})`).join(",\n")}
 ];
}
`;
const file = "src/app/route-paths.generated.ts";
if (
  !(() => {
    try {
      return readFileSync(file, "utf8") === output;
    } catch {
      return false;
    }
  })()
)
  writeFileSync(file, output);
