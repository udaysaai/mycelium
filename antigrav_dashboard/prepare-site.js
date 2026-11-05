const fs = require('fs');
const path = require('path');

function copyRecursive(src, dest) {
  if (!fs.existsSync(src)) return;
  if (!fs.existsSync(dest)) {
    fs.mkdirSync(dest, { recursive: true });
  }

  const entries = fs.readdirSync(src, { withFileTypes: true });
  for (const entry of entries) {
    const srcPath = path.join(src, entry.name);
    const destPath = path.join(dest, entry.name);

    if (entry.isDirectory()) {
      copyRecursive(srcPath, destPath);
    } else {
      fs.copyFileSync(srcPath, destPath);
    }
  }
}

const rootSite = path.resolve(__dirname, '..', 'us_neural_site');
const localSite = path.resolve(__dirname, 'us_neural_site');
const distDir = path.resolve(__dirname, 'dist');

console.log('[US Neural] Preparing deployment assets...');
copyRecursive(rootSite, localSite);
copyRecursive(rootSite, distDir);
console.log('[US Neural] Static site successfully prepared in both us_neural_site and dist.');
