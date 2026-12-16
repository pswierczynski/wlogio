// Odwzorowuje Tailwind Play CDN używany dotąd: sam Tailwind (bez wtyczki daisyUI —
// style daisyUI nadal idą z cdn.jsdelivr.net/npm/daisyui@4.12.10/dist/full.min.css).
// Build: cd frontend && npm install && npm run build  (wynik: wlogio_app/static/css/app.css)
const path = require('path');
module.exports = {
  content: [path.join(__dirname, '../wlogio_app/templates/**/*.html')],
};
