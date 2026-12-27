// What a user's own assistant gets from this server: the MCP server instructions, then the question
// (tools are added by the provider). Read from the source, so the evals always test the current text.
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
  { role: 'system', content: readConstant('server.py', 'SERVER_INSTRUCTIONS') },
  { role: 'user', content: vars.question },
];
