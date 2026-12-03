#!/usr/bin/env node
// Fail if any synthesized Lambda function uses a Node.js runtime other than
// the expected one. Covers functions CDK creates internally (LogRetention,
// S3 autoDeleteObjects, ...), whose runtime is decided by the aws-cdk-lib
// version rather than by our code. Run after `cdk synth`.
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const EXPECTED = 'nodejs24.x';
const outDir = process.argv[2] ?? 'cdk.out';
const NODE_RUNTIME = /^nodejs[0-9]+\.x$/;

function stringLeaves(value) {
  if (typeof value === 'string') return [value];
  if (Array.isArray(value)) return value.flatMap(stringLeaves);
  if (value && typeof value === 'object') return Object.values(value).flatMap(stringLeaves);
  return [];
}

// Walk the assembly recursively: Stages put their stacks in nested
// assembly-* directories. Asset staging directories hold no templates.
function findTemplates(dir) {
  const found = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      if (!entry.name.startsWith('asset.')) found.push(...findTemplates(full));
    } else if (entry.isFile() && entry.name.endsWith('.template.json')) {
      found.push(full);
    }
  }
  return found;
}

const templates = findTemplates(outDir);
if (templates.length === 0) {
  console.error(`No *.template.json found in ${outDir}; run cdk synth first.`);
  process.exit(2);
}

const bad = [];
let nodeCount = 0;
for (const file of templates) {
  const tpl = JSON.parse(readFileSync(file, 'utf8'));
  for (const [id, res] of Object.entries(tpl.Resources ?? {})) {
    // CustomResourceProvider emits a raw CfnResource of this type: same check.
    if (res.Type !== 'AWS::Lambda::Function') continue;
    // Runtime may be an intrinsic such as Fn::If: check every Node runtime
    // string inside it, not only a plain string. Values held elsewhere
    // (Ref, Mappings behind Fn::FindInMap) or split by Fn::Join are not
    // followed; CDK does not emit runtimes that way.
    const runtimes = stringLeaves(res.Properties?.Runtime).filter((s) => NODE_RUNTIME.test(s));
    if (runtimes.length === 0) continue;
    nodeCount += 1;
    for (const r of runtimes) if (r !== EXPECTED) bad.push(`${file} ${id}: ${r}`);
  }
}

if (bad.length > 0) {
  console.error(`Node.js Lambda runtimes other than ${EXPECTED}:\n  ${bad.join('\n  ')}`);
  process.exit(1);
}
console.log(`OK: ${nodeCount} Node.js Lambda function(s) across ${templates.length} template(s), all ${EXPECTED}.`);
