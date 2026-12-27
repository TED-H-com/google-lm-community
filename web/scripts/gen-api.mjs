import { execFileSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import openapiTS, { astToString } from "openapi-typescript";
const schema = JSON.parse(
  execFileSync(
    "python3",
    [
      "../server/tests/isolation_support.py",
      "uv",
      "--directory",
      "../server",
      "run",
      "python",
      "-c",
      "import json; from glm.api.app import create_app; print(json.dumps(create_app().openapi()))",
    ],
    { encoding: "utf8" },
  ),
);
writeFileSync("src/api/generated.ts", astToString(await openapiTS(schema)));

// Used only by development mocks: validate requests against the same server schemas.
writeFileSync(
  "src/mocks/schema.generated.json",
  JSON.stringify(schema.components.schemas, null, 2) + "\n",
);
