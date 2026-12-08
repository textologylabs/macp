import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join, sep } from "node:path";
import { test } from "node:test";
import Ajv2020, { type AnySchema } from "ajv/dist/2020";
import addFormats from "ajv-formats";

interface Fixture {
  name: string;
  schema: string;
  valid: boolean;
  value: unknown;
}

interface GuideSemanticFixture {
  name: string;
  childCounts: number[];
  repeatChildIdAcrossBranches: boolean;
}

interface GuideStep {
  stepId: string;
  text: string;
  children?: GuideStep[];
}

function readJson(path: string): unknown {
  return JSON.parse(readFileSync(path, "utf8"));
}

function isFixture(value: unknown): value is Fixture {
  return (
    typeof value === "object" &&
    value !== null &&
    "name" in value &&
    typeof value.name === "string" &&
    value.name.trim().length > 0 &&
    "schema" in value &&
    typeof value.schema === "string" &&
    value.schema.length > 0 &&
    "valid" in value &&
    typeof value.valid === "boolean" &&
    "value" in value
  );
}

test("shared Draft 2020-12 contract fixtures", async (context) => {
  const contractRoot = join(process.cwd(), "contracts", "v3");
  const schemaRoot = join(contractRoot, "schemas");
  // Schemas in subfolders are named by their path, such as process/initialize-request.
  const schemas = readdirSync(schemaRoot, { recursive: true, encoding: "utf8" })
    .map((name) => name.split(sep).join("/"))
    .filter((name) => name.endsWith(".json"))
    .sort();
  assert.ok(schemas.length > 0, "no contract schemas found");

  // Conditional branches can require properties defined by the enclosing schema.
  const ajv = new Ajv2020({ allErrors: true, strict: true });
  addFormats(ajv);
  for (const file of schemas) {
    const schema = readJson(join(schemaRoot, file));
    assert.ok(
      typeof schema === "object" &&
        schema !== null &&
        "$schema" in schema &&
        schema.$schema === "https://json-schema.org/draft/2020-12/schema",
      `expected a Draft 2020-12 schema: ${file}`,
    );
    ajv.addSchema(schema as AnySchema, file.slice(0, -5));
  }

  const validators = new Map(
    schemas.map((file) => {
      const name = file.slice(0, -5);
      const validator = ajv.getSchema(name);
      assert.ok(validator, `schema did not load: ${name}`);
      return [name, validator] as const;
    }),
  );

  const fixtures = ["fixtures.json", "process-fixtures.json"].flatMap((corpus) => {
    const cases = readJson(join(contractRoot, corpus));
    assert.ok(Array.isArray(cases) && cases.length > 0, `expected a non-empty fixture array: ${corpus}`);
    return cases as unknown[];
  });
  const names = new Set<string>();
  const coverage = new Map<string, Set<boolean>>();

  for (const fixture of fixtures) {
    assert.ok(isFixture(fixture), "malformed contract fixture");
    assert.ok(!names.has(fixture.name), `duplicate fixture: ${fixture.name}`);
    assert.ok(validators.has(fixture.schema), `unknown schema in fixture ${fixture.name}: ${fixture.schema}`);
    names.add(fixture.name);
    const outcomes = coverage.get(fixture.schema) ?? new Set<boolean>();
    outcomes.add(fixture.valid);
    coverage.set(fixture.schema, outcomes);
  }

  for (const name of validators.keys()) {
    assert.equal(coverage.get(name)?.size, 2, `expected positive and negative fixtures for ${name}`);
  }

  for (const fixture of fixtures as Fixture[]) {
    const validate = validators.get(fixture.schema);
    assert.ok(validate);

    await context.test(fixture.name, () => {
      assert.equal(
        validate(fixture.value),
        fixture.valid,
        `${fixture.schema}: ${ajv.errorsText(validate.errors)}`,
      );
    });
  }

  // The service validates plan-wide rules. Ajv checks that these examples fit the wire shape.
  const { cases: semanticFixtures } = readJson(
    join(contractRoot, "guided-semantic-fixtures.json"),
  ) as { cases: GuideSemanticFixture[] };
  for (const fixture of semanticFixtures) {
    await context.test(fixture.name + "-schema-shape", () => {
      const steps = fixture.childCounts.map((count, root) => ({
        stepId: `root-${root}`,
        text: `Review branch ${root}.`,
        children: Array.from({ length: count }, (_, child) => ({
          stepId: `child-${root}-${child}`,
          text: `Review child ${child}.`,
        })),
      }));
      if (fixture.repeatChildIdAcrossBranches) {
        steps[1].children[0].stepId = steps[0].children[0].stepId;
      }
      for (const name of ["message-post-walkthrough-two-levels", "message-drill-three-levels"]) {
        const template = (fixtures as Fixture[]).find((item) => item.name === name);
        assert.ok(template);
        const value = structuredClone(template.value) as {
          body: { guided: { mode: string; steps: GuideStep[] } };
        };
        Object.assign(value.body.guided, { mode: "walkthrough", steps });
        const validate = validators.get(template.schema);
        assert.ok(validate);
        assert.ok(validate(value), ajv.errorsText(validate.errors));
      }
    });
  }
});
