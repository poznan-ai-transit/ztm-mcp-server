// Builds the same messages as src/demo.py: demo system prompt, MCP server instructions, question.
// Both texts are read from the production source, so the evals always test what users get.
const fs = require('fs');
const path = require('path');

const SRC = path.resolve(__dirname, '../../src');

function readConstant(file, name) {
  const source = fs.readFileSync(path.join(SRC, file), 'utf8');
  const match = source.match(new RegExp(`^${name} = """([\\s\\S]*?)"""`, 'm'));
  if (!match) throw new Error(`${name} not found in src/${file}`);
  return match[1];
}

module.exports = ({ vars }) => [
  { role: 'system', content: readConstant('demo.py', 'SYSTEM_PROMPT') },
  { role: 'system', content: readConstant('server.py', 'SERVER_INSTRUCTIONS') },
  { role: 'user', content: vars.question },
];
