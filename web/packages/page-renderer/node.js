import { render } from './index.js';
let input = '';
process.stdin.setEncoding('utf8');
for await (const chunk of process.stdin) {
  input += chunk;
  if (Buffer.byteLength(input) > 2097152) { process.stdout.write(JSON.stringify({ ok: false, errors: [{ line: 1, component: 'limit', message: 'Input exceeds 2 MiB', example: 'Use fewer passages.' }] })); process.exit(0); }
}
try { process.stdout.write(JSON.stringify(render(JSON.parse(input)))); }
catch { process.stdout.write(JSON.stringify({ ok: false, errors: [{ line: 1, component: 'input', message: 'Invalid JSON input', example: '{"draft":"## Answer\\nText"}' }] })); }
