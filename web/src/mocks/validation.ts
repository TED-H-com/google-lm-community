/** JSON-body constraints are generated from the real server, not duplicated fixtures. */
import schemas from "./schema.generated.json";
import { problem } from "./helpers";
type Schema = {
  $ref?: string;
  type?: string;
  enum?: unknown[];
  const?: unknown;
  anyOf?: Schema[];
  required?: string[];
  properties?: Record<string, Schema>;
  additionalProperties?: boolean | Schema;
  items?: Schema;
  minLength?: number;
  maxLength?: number;
  minimum?: number;
  maximum?: number;
  minItems?: number;
  maxItems?: number;
};
const definitions = schemas as Record<string, Schema>;
function accepts(schema: Schema, value: unknown): boolean {
  if (schema.$ref)
    return accepts(definitions[schema.$ref.split("/").at(-1)!], value);
  if (schema.anyOf) return schema.anyOf.some((s) => accepts(s, value));
  if (schema.enum && !schema.enum.includes(value)) return false;
  if ("const" in schema && value !== schema.const) return false;
  if (schema.type === "null") return value === null;
  if (schema.type === "object") {
    if (!value || typeof value !== "object" || Array.isArray(value))
      return false;
    const record = value as Record<string, unknown>;
    if (schema.required?.some((key) => !(key in record))) return false;
    return Object.entries(record).every(([key, v]) => {
      const prop = schema.properties?.[key];
      return prop ? accepts(prop, v) : schema.additionalProperties !== false;
    });
  }
  if (schema.type === "array")
    return (
      Array.isArray(value) &&
      value.length >= (schema.minItems ?? 0) &&
      value.length <= (schema.maxItems ?? Infinity) &&
      value.every((v) => !schema.items || accepts(schema.items, v))
    );
  if (schema.type === "string")
    return (
      typeof value === "string" &&
      Array.from(value).length >= (schema.minLength ?? 0) &&
      Array.from(value).length <= (schema.maxLength ?? Infinity)
    );
  if (schema.type === "boolean") return typeof value === "boolean";
  if (schema.type === "integer" || schema.type === "number")
    return (
      typeof value === "number" &&
      Number.isFinite(value) &&
      (schema.type !== "integer" || Number.isInteger(value)) &&
      value >= (schema.minimum ?? -Infinity) &&
      value <= (schema.maximum ?? Infinity)
    );
  return true;
}
export function validateSchema(name: keyof typeof schemas, value: unknown): boolean {
  const schema = definitions[name];
  return schema ? accepts(schema, value) : false;
}
export function validateBody(name: keyof typeof schemas, body: unknown) {
  const schema = definitions[name];
  if (!accepts(schema, body))
    return problem(422, "validation_error", "Invalid request");
  // Closed request schemas reject unknown fields above. Extension-compatible schemas
  // must still avoid assigning ignored fields into mock state.
  if (
    body &&
    typeof body === "object" &&
    schema.properties &&
    schema.additionalProperties !== true
  ) {
    for (const key of Object.keys(body))
      if (!(key in schema.properties))
        delete (body as Record<string, unknown>)[key];
  }
  return null;
}
