import * as esbuild from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';

await esbuild.build({
  entryPoints: ['src/index.js'],
  outfile: 'template.js',
  bundle: true,
  minify: true,
  format: 'cjs',
  platform: 'node',
  target: 'node18',
  write: true,
});

const out = fs.readFileSync('template.js', 'utf8');
if (!out.includes('__CAT_SOURCES_PLACEHOLDER_9f3a__')) {
  throw new Error('placeholder missing in template.js');
}
console.log('template.js built', out.length, 'bytes');
