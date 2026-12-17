/**
 * US NEURAL (us-neural.me) — Industrial Interaction & Motion Engine
 * Linear / Cursor / Raycast Industrial Minimalist UX
 * Zero external dependencies.
 */

document.addEventListener('DOMContentLoaded', () => {
  initCustomCursor();
  initCliCopy();
  initCodeTabs();
  initTableFilter();
  initManifestCopy();
  initDownloadPage();
});

/* --------------------------------------------------------------------------
   1. Interactive Industrial Custom Cursor (Dot + Spring Lerp Ring)
   -------------------------------------------------------------------------- */
function initCustomCursor() {
  const dot = document.getElementById('cursor-dot');
  const ring = document.getElementById('cursor-ring');

  if (!dot || !ring) return;

  // Don't run on touch or coarse pointer devices
  if (window.matchMedia('(hover: none) or (pointer: coarse)').matches) {
    dot.style.display = 'none';
    ring.style.display = 'none';
    return;
  }

  let mouseX = -100;
  let mouseY = -100;
  let ringX = -100;
  let ringY = -100;
  let isVisible = false;
  let isHoveringInteractive = false;
  let isHoveringCode = false;

  // Hide initially until mouse enters
  dot.classList.add('custom-cursor-hidden');
  ring.classList.add('custom-cursor-hidden');

  // Track mouse coordinates directly
  window.addEventListener('mousemove', (e) => {
    mouseX = e.clientX;
    mouseY = e.clientY;

    if (!isVisible) {
      isVisible = true;
      ringX = mouseX;
      ringY = mouseY;
      dot.classList.remove('custom-cursor-hidden');
      ring.classList.remove('custom-cursor-hidden');
    }

    // Direct translation for the dot (0ms latency response)
    dot.style.transform = `translate3d(${mouseX}px, ${mouseY}px, 0) translate(-50%, -50%)`;
  }, { passive: true });

  // Smooth trailing spring/lerp loop for the outer reticle ring
  function renderRing() {
    if (isVisible) {
      // Lerp smoothing factor: 0.16 provides crisp responsiveness with fluid inertia
      ringX += (mouseX - ringX) * 0.16;
      ringY += (mouseY - ringY) * 0.16;

      ring.style.transform = `translate3d(${ringX}px, ${ringY}px, 0) translate(-50%, -50%)`;
    }
    requestAnimationFrame(renderRing);
  }
  requestAnimationFrame(renderRing);

  // Mouse leave / enter window boundaries
  document.addEventListener('mouseleave', () => {
    isVisible = false;
    dot.classList.add('custom-cursor-hidden');
    ring.classList.add('custom-cursor-hidden');
  });

  document.addEventListener('mouseenter', () => {
    isVisible = true;
    dot.classList.remove('custom-cursor-hidden');
    ring.classList.remove('custom-cursor-hidden');
  });

  // Mouse click / active press feedback
  window.addEventListener('mousedown', () => {
    ring.classList.add('cursor-active');
  });

  window.addEventListener('mouseup', () => {
    ring.classList.remove('cursor-active');
  });

  // Delegated hover detection for interactive & code elements
  const interactiveSelector = [
    'a',
    'button',
    'input',
    'select',
    'textarea',
    '[role="button"]',
    '.filter-btn',
    '.cli-copy-btn',
    '.action-btn',
    '.code-tab-btn',
    '.manifest-hash-val',
    '.cli-pill-wrap',
    '.arch-card',
    '.gp-card',
    '.benchmark-table tr'
  ].join(', ');

  const codeSelector = [
    'pre',
    'code',
    '.col-mono',
    '.code-body',
    '.term-body',
    '.manifest-block'
  ].join(', ');

  document.addEventListener('mouseover', (e) => {
    const target = e.target;

    // Check code hover first
    if (target.closest(codeSelector)) {
      if (!isHoveringCode) {
        isHoveringCode = true;
        ring.classList.add('cursor-code');
      }
    } else if (isHoveringCode) {
      isHoveringCode = false;
      ring.classList.remove('cursor-code');
    }

    // Check interactive element hover
    if (target.closest(interactiveSelector)) {
      if (!isHoveringInteractive) {
        isHoveringInteractive = true;
        ring.classList.add('cursor-hover');
        dot.classList.add('cursor-hover');
      }
    } else if (isHoveringInteractive) {
      isHoveringInteractive = false;
      ring.classList.remove('cursor-hover');
      dot.classList.remove('cursor-hover');
    }
  });
}

/* --------------------------------------------------------------------------
   2. CLI Snippet Copy to Clipboard
   -------------------------------------------------------------------------- */
function initCliCopy() {
  const copyBtn = document.getElementById('cli-copy');
  const copyLabel = document.getElementById('cli-copy-label');
  const cliCmd = document.getElementById('cli-cmd');

  if (!copyBtn || !cliCmd) return;

  copyBtn.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(cliCmd.textContent.trim());
      copyBtn.classList.add('copied');
      copyLabel.textContent = 'Copied!';
      setTimeout(() => {
        copyBtn.classList.remove('copied');
        copyLabel.textContent = 'Copy';
      }, 2000);
    } catch (err) {
      fallbackCopyText(cliCmd.textContent.trim());
      copyLabel.textContent = 'Copied!';
      setTimeout(() => { copyLabel.textContent = 'Copy'; }, 2000);
    }
  });
}

/* --------------------------------------------------------------------------
   3. Code Tabs & Snippet Copy
   -------------------------------------------------------------------------- */
function initCodeTabs() {
  const tabButtons = document.querySelectorAll('.code-tab-btn');
  const snippets = {
    python: document.getElementById('snippet-python'),
    typescript: document.getElementById('snippet-typescript'),
    mcp: document.getElementById('snippet-mcp')
  };
  const copyBtn = document.getElementById('code-copy-btn');
  const copyText = document.getElementById('code-copy-text');

  let activeTab = 'python';

  tabButtons.forEach(btn => {
    btn.addEventListener('click', () => {
      const tab = btn.getAttribute('data-tab');
      if (!tab || tab === activeTab) return;

      activeTab = tab;

      tabButtons.forEach(b => b.classList.remove('active'));
      btn.classList.add('active');

      Object.keys(snippets).forEach(key => {
        if (snippets[key]) {
          snippets[key].classList.toggle('active', key === tab);
        }
      });
    });
  });

  if (copyBtn) {
    copyBtn.addEventListener('click', async () => {
      const activeSnippet = snippets[activeTab];
      if (!activeSnippet) return;

      const code = activeSnippet.innerText || activeSnippet.textContent;
      try {
        await navigator.clipboard.writeText(code.trim());
        copyText.textContent = 'Copied!';
        setTimeout(() => { copyText.textContent = 'Copy snippet'; }, 2000);
      } catch (err) {
        fallbackCopyText(code.trim());
        copyText.textContent = 'Copied!';
        setTimeout(() => { copyText.textContent = 'Copy snippet'; }, 2000);
      }
    });
  }
}

/* --------------------------------------------------------------------------
   4. Reconciliation Table Filter
   -------------------------------------------------------------------------- */
function initTableFilter() {
  const filterBtns = document.querySelectorAll('.filter-btn');
  const rows = document.querySelectorAll('#recon-table tbody tr');

  filterBtns.forEach(btn => {
    btn.addEventListener('click', () => {
      const filter = btn.getAttribute('data-filter');
      if (!filter) return;

      filterBtns.forEach(b => b.classList.remove('active'));
      btn.classList.add('active');

      rows.forEach(row => {
        const rowType = row.getAttribute('data-type');
        if (filter === 'all') {
          row.style.display = '';
        } else if (filter === 'matched') {
          row.style.display = rowType === 'matched' ? '' : 'none';
        } else if (filter === 'exception') {
          row.style.display = rowType === 'exception' ? '' : 'none';
        }
      });
    });
  });
}

/* --------------------------------------------------------------------------
   5. Row Review Action (Accept / Flag)
   -------------------------------------------------------------------------- */
window.handleRowAction = function(rowId, action) {
  const row = document.getElementById(rowId);
  if (!row) return;

  const actionCell = row.querySelector('td:last-child');
  if (!actionCell) return;

  if (action === 'accepted') {
    actionCell.innerHTML = '<span class="status-tag ok">Manually Accepted</span>';
    const varianceCell = row.querySelector('.col-warn-variance');
    if (varianceCell) {
      varianceCell.className = 'col-zero-variance';
      varianceCell.innerHTML = '&#8377;0.00 (Approved)';
    }
  } else if (action === 'flagged') {
    actionCell.innerHTML = '<span class="status-tag warn">Escalated to Auditor</span>';
    const varianceCell = row.querySelector('.col-warn-variance');
    if (varianceCell) {
      varianceCell.innerHTML = '&#8377;0.00 (Flagged)';
    }
  }
};

/* --------------------------------------------------------------------------
   6. Manifest Hash Copy
   -------------------------------------------------------------------------- */
function initManifestCopy() {
  const manifestElem = document.getElementById('manifest-hash');
  if (!manifestElem) return;

  manifestElem.addEventListener('click', async () => {
    const hash = manifestElem.textContent.trim();
    try {
      await navigator.clipboard.writeText(hash);
      const originalText = manifestElem.textContent;
      manifestElem.textContent = 'Copied SHA-256 Manifest!';
      setTimeout(() => {
        manifestElem.textContent = originalText;
      }, 1800);
    } catch (err) {
      fallbackCopyText(hash);
    }
  });
}

/* --------------------------------------------------------------------------
   Fallback Clipboard Copy Helper
   -------------------------------------------------------------------------- */
function fallbackCopyText(text) {
  const textArea = document.createElement('textarea');
  textArea.value = text;
  textArea.style.top = '0';
  textArea.style.left = '0';
  textArea.style.position = 'fixed';
  textArea.style.opacity = '0';
  document.body.appendChild(textArea);
  textArea.focus();
  textArea.select();
  try {
    document.execCommand('copy');
  } catch (err) {
    console.error('Fallback clipboard copy failed:', err);
  }
  document.body.removeChild(textArea);
}

/* --------------------------------------------------------------------------
   7. Dedicated Download Page (Hash, SDK, Daemon & Docker Copy)
   -------------------------------------------------------------------------- */
function initDownloadPage() {
  function bindCopy(btnId, targetId, labelId, defaultLabel = 'Copy') {
    const btn = document.getElementById(btnId);
    const target = document.getElementById(targetId);
    const label = labelId ? document.getElementById(labelId) : null;

    if (!btn || !target) return;

    btn.addEventListener('click', async () => {
      const text = target.textContent.trim();
      try {
        await navigator.clipboard.writeText(text);
        btn.classList.add('copied');
        if (label) label.textContent = 'Copied!';
        setTimeout(() => {
          btn.classList.remove('copied');
          if (label) label.textContent = defaultLabel;
        }, 2000);
      } catch (err) {
        fallbackCopyText(text);
        if (label) label.textContent = 'Copied!';
        setTimeout(() => { if (label) label.textContent = defaultLabel; }, 2000);
      }
    });
  }

  bindCopy('copy-hash-btn', 'sha256-hash', 'copy-hash-label', 'Copy SHA-256');
  bindCopy('cli-sdk-copy', 'cli-sdk-cmd', 'cli-sdk-label', 'Copy');
  bindCopy('cli-daemon-copy', 'cli-daemon-cmd', 'cli-daemon-label', 'Copy');
  bindCopy('cli-docker-copy', 'cli-docker-cmd', 'cli-docker-label', 'Copy');
}
