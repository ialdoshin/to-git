// JSON.stringify с отступом 2, но короткие массивы скаляров и пустой patternProperties — в одну строку.
module.exports = function format(value) {
  return (
    JSON.stringify(value, null, 2)
      .replace(/\[\s+((?:"[^"\n]*"|-?[\d.e+]+)(?:,\s+(?:"[^"\n]*"|-?[\d.e+]+))*)\s+\]/g, (_, items) =>
        "[" + items.split(/,\s+/).join(", ") + "]"
      )
      .replace(/\{\s+"\^\.\{1,256\}\$": \{\}\s+\}/g, '{ "^.{1,256}$": {} }') + "\n"
  );
};
