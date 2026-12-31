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

// vars.today is optional: chat apps usually tell the model the current date.
module.exports = ({ vars }) => [
  { role: 'system', content: readConstant('server.py', 'SERVER_INSTRUCTIONS') },
  ...(vars.today ? [{ role: 'system', content: `Today is ${vars.today}.` }] : []),
  { role: 'user', content: vars.question },
];
