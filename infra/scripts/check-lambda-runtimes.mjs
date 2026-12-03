#!/usr/bin/env node
// Fail if any synthesized Lambda function uses a Node.js runtime other than
// the expected one. Covers functions CDK creates internally (LogRetention,
// S3 autoDeleteObjects, ...), whose runtime is decided by the aws-cdk-lib
// version rather than by our code. Run after `cdk synth`.
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const EXPECTED = 'nodejs24.x';
const outDir = process.argv[2] ?? 'cdk.out';

const templates = readdirSync(outDir).filter((f) => f.endsWith('.template.json'));
if (templates.length === 0) {
  console.error(`No *.template.json found in ${outDir}; run cdk synth first.`);
  process.exit(2);
}

const bad = [];
let nodeCount = 0;
for (const file of templates) {
  const tpl = JSON.parse(readFileSync(join(outDir, file), 'utf8'));
  for (const [id, res] of Object.entries(tpl.Resources ?? {})) {
    // Custom resource providers synthesize as AWS::Lambda::Function too, but
    // CustomResourceProvider emits a raw CfnResource of that type: same check.
    if (res.Type !== 'AWS::Lambda::Function') continue;
    const runtime = res.Properties?.Runtime;
    if (typeof runtime !== 'string' || !runtime.startsWith('nodejs')) continue;
    nodeCount += 1;
    if (runtime !== EXPECTED) bad.push(`${file} ${id}: ${runtime}`);
  }
}

if (bad.length > 0) {
  console.error(`Node.js Lambda runtimes other than ${EXPECTED}:\n  ${bad.join('\n  ')}`);
  process.exit(1);
}
console.log(`OK: ${nodeCount} Node.js Lambda function(s) across ${templates.length} template(s), all ${EXPECTED}.`);
