import { describe, expect, it } from "vitest";
import fixture from "./fixtures/site-topology.json";
import {
  AVAILABILITY_POLICIES,
  CLIENT_CONNECTIONS,
  ISSUE_SEVERITIES,
  IncompatibleSchemaError,
  LINK_MEDIA,
  NODE_KINDS,
  NODE_STATES,
  SCHEMA_VERSION,
  SITE_HEALTH_VERSION,
  TIMELINE_VERSION,
  type SiteHealthSnapshot,
  type TimelineSnapshot,
  TOPOLOGY_STATUSES,
  UNRESOLVED_REASONS,
  parseSnapshot,
  type SiteTopology,
  type TopologyEdge,
  type TopologyIssue,
  type TopologyNode,
  type PortEntry,
  type PortInventory,
  type PortPoe,
  type TopologyTruncation,
  type TopologyUnresolved,
} from "../src/contract";

it("supports additive timeline v2 metadata and older snapshots", () => {
  const snapshots: TimelineSnapshot[] = [
    { version: 1, status: "ok", items: [{ kind: "motion" }] },
    {
      version: TIMELINE_VERSION,
      status: "ok",
      items: [
        { kind: "smartDetectZone", smart_detect_types: ["person", "vehicle"] },
      ],
    },
  ];
  expect(TIMELINE_VERSION).toBe(2);
  expect(snapshots[0]!.items![0]!.smart_detect_types).toBeUndefined();
  expect(snapshots[1]!.items![0]!.smart_detect_types).toEqual([
    "person",
    "vehicle",
  ]);
});

it("supports the site health v2 optional section and older snapshots", () => {
  const snapshots: SiteHealthSnapshot[] = [
    { version: 1, health: { level: "healthy" } },
    {
      version: SITE_HEALTH_VERSION,
      attention_devices: [],
      optional_offline_count: 1,
      optional_offline_devices: [
        { id: null, name: "Garden", kind: "access_point", state: "offline" },
      ],
    },
  ];
  expect(SITE_HEALTH_VERSION).toBe(2);
  expect(snapshots[0]!.optional_offline_count).toBeUndefined();
  expect(snapshots[1]!.optional_offline_devices![0]!.id).toBeNull();
});

type FieldSpec =
  | { kind: "string" | "number" | "boolean"; optional?: true }
  | { kind: "enum"; values: readonly string[]; optional?: true }
  | {
      kind: "object" | "array";
      fields: Record<string, FieldSpec>;
      optional?: true;
    };

const POE_SPEC = {
  enabled: { kind: "boolean", optional: true },
  state: { kind: "string", optional: true },
  standard: { kind: "string", optional: true },
  type: { kind: "number", optional: true },
} satisfies Record<keyof PortPoe, FieldSpec>;

const PORT_SPEC = {
  idx: { kind: "number" },
  connector: { kind: "string", optional: true },
  state: { kind: "string", optional: true },
  speed_mbps: { kind: "number", optional: true },
  max_speed_mbps: { kind: "number", optional: true },
  poe: { kind: "object", fields: POE_SPEC, optional: true },
} satisfies Record<keyof PortEntry, FieldSpec>;

const PORT_INVENTORY_SPEC = {
  status: { kind: "enum", values: ["ok", "unknown", "stale", "unavailable"] },
  ports: { kind: "array", fields: PORT_SPEC, optional: true },
} satisfies Record<keyof PortInventory, FieldSpec>;

// `satisfies Record<keyof X, FieldSpec>` makes TypeScript reject a spec that
// misses or invents a field, so these specs cannot drift from contract.ts.
const NODE_SPEC = {
  id: { kind: "string" },
  kind: { kind: "enum", values: NODE_KINDS },
  name: { kind: "string" },
  state: { kind: "enum", values: NODE_STATES },
  model: { kind: "string", optional: true },
  ha_device_id: { kind: "string", optional: true },
  connection: { kind: "enum", values: CLIENT_CONNECTIONS, optional: true },
  vlan_id: { kind: "number", optional: true },
  network_name: { kind: "string", optional: true },
  port_inventory: {
    kind: "object",
    fields: PORT_INVENTORY_SPEC,
    optional: true,
  },
  availability_policy: {
    kind: "enum",
    values: AVAILABILITY_POLICIES,
    optional: true,
  },
} satisfies Record<keyof TopologyNode, FieldSpec>;

const EDGE_SPEC = {
  source: { kind: "string" },
  target: { kind: "string" },
  medium: { kind: "enum", values: LINK_MEDIA },
  speed_mbps: { kind: "number", optional: true },
  parent_port: { kind: "number", optional: true },
  child_port: { kind: "number", optional: true },
  poe_power_w: { kind: "number", optional: true },
} satisfies Record<keyof TopologyEdge, FieldSpec>;

const ISSUE_SPEC = {
  code: { kind: "string" },
  severity: { kind: "enum", values: ISSUE_SEVERITIES },
} satisfies Record<keyof TopologyIssue, FieldSpec>;

const UNRESOLVED_SPEC = {
  node_id: { kind: "string" },
  reason: { kind: "enum", values: UNRESOLVED_REASONS },
} satisfies Record<keyof TopologyUnresolved, FieldSpec>;

const TRUNCATION_SPEC = {
  clients_total: { kind: "number" },
  clients_included: { kind: "number" },
} satisfies Record<keyof TopologyTruncation, FieldSpec>;

const LIST_FIELDS = [
  "nodes",
  "edges",
  "issues",
  "unresolved",
  "truncation",
] as const;
const SNAPSHOT_SPEC = {
  schema_version: { kind: "number" },
  entry_id: { kind: "string" },
  site_id: { kind: "string" },
  site_name: { kind: "string" },
  revision: { kind: "string" },
  status: { kind: "enum", values: TOPOLOGY_STATUSES },
} satisfies Record<
  Exclude<keyof SiteTopology, (typeof LIST_FIELDS)[number]>,
  FieldSpec
>;

function checkObject(
  value: unknown,
  spec: Record<string, FieldSpec>,
  where: string,
  extra: readonly string[] = [],
): void {
  expect(typeof value, where).toBe("object");
  const record = value as Record<string, unknown>;
  for (const key of Object.keys(record)) {
    expect(
      [...Object.keys(spec), ...extra],
      `${where}: unexpected field "${key}"`,
    ).toContain(key);
  }
  for (const [key, field] of Object.entries(spec)) {
    const v = record[key];
    if (v === undefined) {
      expect(field.optional, `${where}: missing "${key}"`).toBe(true);
    } else if (field.kind === "enum") {
      expect(field.values, `${where}.${key}`).toContain(v);
    } else if (field.kind === "object") {
      checkObject(v, field.fields, `${where}.${key}`);
    } else if (field.kind === "array") {
      expect(Array.isArray(v), `${where}.${key}`).toBe(true);
      (v as unknown[]).forEach((item, i) =>
        checkObject(item, field.fields, `${where}.${key}[${i}]`),
      );
    } else {
      expect(typeof v, `${where}.${key}`).toBe(field.kind);
    }
  }
}

function checkSnapshot(raw: unknown): void {
  checkObject(raw, SNAPSHOT_SPEC, "snapshot", LIST_FIELDS);
  const s = raw as SiteTopology;
  s.nodes.forEach((n, i) => checkObject(n, NODE_SPEC, `nodes[${i}]`));
  s.edges.forEach((e, i) => checkObject(e, EDGE_SPEC, `edges[${i}]`));
  s.issues.forEach((x, i) => checkObject(x, ISSUE_SPEC, `issues[${i}]`));
  s.unresolved.forEach((u, i) =>
    checkObject(u, UNRESOLVED_SPEC, `unresolved[${i}]`),
  );
  if (s.truncation !== null)
    checkObject(s.truncation, TRUNCATION_SPEC, "truncation");
}

describe("shared contract fixture (generated by tests/test_topology.py)", () => {
  it("matches contract.ts field for field", () => {
    checkSnapshot(fixture);
  });

  it("parses unchanged and references only known nodes", () => {
    const snapshot = parseSnapshot(fixture);
    expect(snapshot.schema_version).toBe(SCHEMA_VERSION);
    const ids = new Set(snapshot.nodes.map((n) => n.id));
    for (const edge of snapshot.edges) {
      expect(ids.has(edge.source) && ids.has(edge.target)).toBe(true);
    }
    // source is the CHILD: the core switch hangs off the gateway.
    expect(snapshot.edges).toContainEqual(
      expect.objectContaining({
        source: "dev:uuid-core",
        target: "dev:uuid-gw",
      }),
    );
  });

  it("sends an availability policy for devices only", () => {
    for (const node of parseSnapshot(fixture).nodes) {
      const isDevice = node.kind !== "client" && node.kind !== "wan";
      expect(node.availability_policy !== undefined, node.id).toBe(isDevice);
    }
  });

  it("rejects a field the contract does not define", () => {
    const tampered = JSON.parse(JSON.stringify(fixture)) as {
      nodes: Record<string, unknown>[];
    };
    tampered.nodes[0]!.mac = "aa:bb:cc:dd:ee:ff";
    expect(() => checkSnapshot(tampered)).toThrow(/unexpected field "mac"/);
  });
});

describe("parseSnapshot", () => {
  it.each([1, 3, 5])("rejects schema version %i as incompatible", (version) => {
    expect(() =>
      parseSnapshot({ ...fixture, schema_version: version }),
    ).toThrow(IncompatibleSchemaError);
  });

  it.each([
    null,
    [],
    "x",
    { ...fixture, nodes: "no" },
    { ...fixture, revision: 5 },
  ])("rejects a malformed payload %#", (raw) => {
    expect(() => parseSnapshot(raw)).toThrow(TypeError);
  });
});
