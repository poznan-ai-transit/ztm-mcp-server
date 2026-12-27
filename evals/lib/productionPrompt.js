// Server instructions (read from src/server.py) + the user's question.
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
