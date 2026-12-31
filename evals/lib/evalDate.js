// The date used in the questions: EVAL_DATE (YYYY-MM-DD) or today in Poznań.
module.exports = () => ({
  output: process.env.EVAL_DATE || new Date().toLocaleDateString('sv-SE', { timeZone: 'Europe/Warsaw' }),
});
