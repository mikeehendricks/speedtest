(() => {
  'use strict';

  const TEST_DURATION_MS = 8000;
  const PING_SAMPLES = 8;
  const INITIAL_UPLOAD_BYTES = 4096;
  const INITIAL_DOWNLOAD_CHUNK_BYTES = 256 * 1024;
  const MIN_DOWNLOAD_CHUNK_BYTES = 64 * 1024;
  const MAX_UPLOAD_CHUNK_BYTES = 2 * 1024 * 1024;
  const MAX_DOWNLOAD_CHUNK_BYTES = 16 * 1024 * 1024;
  const GAUGE_ARC_LENGTH = 393;
  const GAUGE_INITIAL_MAX_MBPS = 100;
  const GAUGE_MIN_MAX_MBPS = 1;
  const GAUGE_HEADROOM_FACTOR = 1.5;
  const GAUGE_SCALE_STEPS = [1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10];
  const GAUGE_CENTER_X = 160;
  const GAUGE_CENTER_Y = 155;
  const GAUGE_NEEDLE_LENGTH = 106;

  const elements = {
    start: document.getElementById('start-test'),
    buttonLabel: document.querySelector('.start-button-label'),
    testHint: document.getElementById('test-hint'),
    testState: document.getElementById('test-state'),
    testStateText: document.getElementById('test-state-text'),
    measurementTitle: document.getElementById('measurement-title'),
    serverHealth: document.getElementById('server-health'),
    serverName: document.getElementById('server-name'),
    serverAddress: document.getElementById('server-address'),
    clientIp: document.getElementById('client-ip'),
    appVersion: document.getElementById('app-version'),
    gauge: document.getElementById('speed-gauge'),
    gaugeValue: document.getElementById('gauge-value'),
    gaugeUnit: document.getElementById('gauge-unit'),
    gaugeMaxLabel: document.getElementById('gauge-max-label'),
    gaugeProgress: document.getElementById('gauge-progress'),
    gaugeNeedleShadow: document.getElementById('gauge-needle-shadow'),
    gaugeNeedle: document.getElementById('gauge-needle'),
    ping: document.getElementById('ping-value'),
    jitter: document.getElementById('jitter-value'),
    download: document.getElementById('download-value'),
    upload: document.getElementById('upload-value'),
    downloadFootnote: document.getElementById('download-footnote'),
    uploadFootnote: document.getElementById('upload-footnote'),
    progressCaption: document.getElementById('progress-caption'),
    copyButton: document.getElementById('copy-result'),
    copyLabel: document.getElementById('copy-label'),
    errorBox: document.getElementById('error-message'),
    errorText: document.getElementById('error-text'),
    dismissError: document.getElementById('dismiss-error'),
    announcement: document.getElementById('announcement'),
  };

  const phaseElements = {
    ping: document.getElementById('phase-ping'),
    download: document.getElementById('phase-download'),
    upload: document.getElementById('phase-upload'),
  };
  const metricCards = {
    ping: document.querySelector('.metric-latency'),
    download: document.querySelector('.metric-download'),
    upload: document.querySelector('.metric-upload'),
  };

  let serverConfig = null;
  let gaugeMaxMbps = GAUGE_INITIAL_MAX_MBPS;
  let testRunning = false;
  let lastResult = null;
  let copyResetTimer = 0;

  function formatNumber(value, digits = 1) {
    if (!Number.isFinite(value) || value < 0) return '—';
    return new Intl.NumberFormat('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }).format(value);
  }

  function formatMbps(value) {
    if (!Number.isFinite(value) || value < 0) return '—';
    if (value >= 10000) return `${(value / 1000).toFixed(1)}k`;
    if (value === 0) return formatNumber(0, 1);
    if (value < 0.001) return '<0.001';
    if (value < 0.1) return formatNumber(value, 3);
    if (value < 1) return formatNumber(value, 2);
    return formatNumber(value, 1);
  }

  function setState(state, label, title) {
    elements.testState.dataset.state = state;
    elements.testStateText.textContent = label;
    if (title) elements.measurementTitle.textContent = title;
  }

  function announce(message) {
    elements.announcement.textContent = message;
  }

  function formatGaugeMaximum(value) {
    if (value >= 10000) return `${(value / 1000).toFixed(value % 1000 === 0 ? 0 : 1)}k`;
    return new Intl.NumberFormat('en-US', {
      maximumFractionDigits: Number.isInteger(value) ? 0 : 1,
    }).format(value);
  }

  function niceGaugeMaximum(requiredMbps) {
    const safeRequired = Math.max(GAUGE_MIN_MAX_MBPS, requiredMbps);
    const magnitude = 10 ** Math.floor(Math.log10(safeRequired));
    const normalized = safeRequired / magnitude;
    const step = GAUGE_SCALE_STEPS.find((candidate) => normalized <= candidate + Number.EPSILON) || 10;
    return Number((step * magnitude).toPrecision(12));
  }

  function setGaugeMaximumForBandwidth(speedMbps, onlyGrow = false) {
    const nextMaximum = niceGaugeMaximum(speedMbps * GAUGE_HEADROOM_FACTOR);
    if (onlyGrow && nextMaximum <= gaugeMaxMbps) return;
    if (nextMaximum === gaugeMaxMbps) return;
    gaugeMaxMbps = nextMaximum;
    elements.gaugeMaxLabel.textContent = formatGaugeMaximum(gaugeMaxMbps);
  }

  function setGauge(speedMbps, accessibleLabel) {
    const safeSpeed = Number.isFinite(speedMbps) && speedMbps > 0 ? speedMbps : 0;
    if (safeSpeed > 0) setGaugeMaximumForBandwidth(safeSpeed, true);
    const fraction = Math.max(0, Math.min(1, safeSpeed / gaugeMaxMbps));
    const offset = GAUGE_ARC_LENGTH * (1 - fraction);
    const degrees = -90 + (180 * fraction);
    const radians = (degrees * Math.PI) / 180;
    const needleX = String((GAUGE_CENTER_X + GAUGE_NEEDLE_LENGTH * Math.sin(radians)).toFixed(2));
    const needleY = String((GAUGE_CENTER_Y - GAUGE_NEEDLE_LENGTH * Math.cos(radians)).toFixed(2));
    const valueLabel = accessibleLabel || `Speed ${formatMbps(safeSpeed)} megabits per second`;

    elements.gaugeValue.textContent = formatMbps(safeSpeed);
    elements.gaugeUnit.textContent = 'Mbps';
    elements.gaugeProgress.setAttribute('stroke-dashoffset', String(offset));
    elements.gaugeNeedleShadow.setAttribute('x2', needleX);
    elements.gaugeNeedleShadow.setAttribute('y2', needleY);
    elements.gaugeNeedle.setAttribute('x2', needleX);
    elements.gaugeNeedle.setAttribute('y2', needleY);
    elements.gauge.setAttribute(
      'aria-label',
      `${valueLabel}; scale maximum ${formatGaugeMaximum(gaugeMaxMbps)} megabits per second`,
    );
  }

  function setPhase(name, phase, statusText) {
    const item = phaseElements[name];
    if (!item) return;
    item.dataset.phase = phase;
    const status = item.querySelector('.phase-status');
    if (status) status.textContent = statusText;
  }

  function setMetric(metric, value, options = {}) {
    if (metric === 'ping') elements.ping.textContent = formatNumber(value, 1);
    if (metric === 'jitter') elements.jitter.textContent = formatNumber(value, 1);
    if (metric === 'download') elements.download.textContent = formatMbps(value);
    if (metric === 'upload') elements.upload.textContent = formatMbps(value);
    if (options.complete) {
      if (metricCards[metric]) {
        metricCards[metric].classList.remove('is-active');
        metricCards[metric].classList.add('is-complete');
      }
      if (metric === 'download') elements.downloadFootnote.textContent = 'Measured';
      if (metric === 'upload') elements.uploadFootnote.textContent = 'Measured';
    }
  }

  function setActiveMetric(metric) {
    Object.values(metricCards).forEach((card) => {
      card.classList.remove('is-active');
    });
    if (metricCards[metric]) {
      metricCards[metric].classList.add('is-active');
      metricCards[metric].classList.remove('is-complete');
    }
  }

  function hideError() {
    elements.errorBox.hidden = true;
  }

  function showError(message) {
    elements.errorText.textContent = message;
    elements.errorBox.hidden = false;
    announce(message);
  }

  function makeTimeoutSignal(timeoutMs) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), timeoutMs);
    return { signal: controller.signal, cancel: () => window.clearTimeout(timer) };
  }

  async function fetchTimed(url, options, timeoutMs) {
    const timeout = makeTimeoutSignal(timeoutMs);
    try {
      return await fetch(url, { ...options, signal: timeout.signal });
    } finally {
      timeout.cancel();
    }
  }

  async function connectToServer({ showFailure = true } = {}) {
    elements.serverHealth.textContent = 'Connecting';
    try {
      const response = await fetchTimed('/api/config', { cache: 'no-store', headers: { Accept: 'application/json' } }, 4000);
      if (!response.ok) throw new Error('Server did not respond');
      const config = await response.json();
      if (
        typeof config.name !== 'string' ||
        !Number.isSafeInteger(config.maxDownloadBytes) || config.maxDownloadBytes < 1024 ||
        !Number.isSafeInteger(config.maxUploadBytes) || config.maxUploadBytes < 1024
      ) {
        throw new Error('Server configuration is invalid');
      }
      const clientIp = (typeof config.clientIp === 'string' && config.clientIp.trim()) ||
        (response.headers.get('X-NetSpeed-Client-IP') || '').trim() || 'Unavailable';
      const version = (typeof config.version === 'string' && config.version.trim()) ||
        (response.headers.get('X-NetSpeed-Version') || '').trim() || 'Unknown';
      serverConfig = { ...config, clientIp, version };
      elements.serverName.textContent = config.name;
      elements.serverAddress.textContent = window.location.host || 'This self-hosted instance';
      elements.clientIp.textContent = clientIp;
      elements.appVersion.textContent = version;
      elements.serverHealth.textContent = 'Server online';
      elements.serverHealth.parentElement.dataset.state = 'online';
      elements.start.disabled = testRunning;
      elements.buttonLabel.textContent = testRunning ? 'TESTING' : (lastResult ? 'RUN AGAIN' : 'START TEST');
      if (!testRunning && !lastResult) elements.testHint.textContent = 'A typical test takes about 20 seconds.';
      if (showFailure) hideError();
      return true;
    } catch (_error) {
      serverConfig = null;
      elements.serverName.textContent = 'Server not responding';
      elements.serverAddress.textContent = 'Check your connection and retry';
      elements.clientIp.textContent = 'Unavailable';
      elements.appVersion.textContent = 'Unavailable';
      elements.serverHealth.textContent = 'Server offline';
      elements.serverHealth.parentElement.dataset.state = 'offline';
      elements.start.disabled = testRunning;
      elements.buttonLabel.textContent = testRunning ? 'TESTING' : 'RETRY CONNECTION';
      elements.testHint.textContent = 'The test server could not be reached.';
      setState('offline', 'OFFLINE', 'Waiting for server');
      if (showFailure) showError('NetSpeed could not reach its test server. Check the connection, then retry.');
      return false;
    }
  }

  function median(values) {
    const sorted = [...values].sort((left, right) => left - right);
    const middle = Math.floor(sorted.length / 2);
    if (sorted.length % 2) return sorted[middle];
    return (sorted[middle - 1] + sorted[middle]) / 2;
  }

  function meanAbsoluteJitter(values) {
    if (values.length < 2) return 0;
    let total = 0;
    for (let index = 1; index < values.length; index += 1) {
      total += Math.abs(values[index] - values[index - 1]);
    }
    return total / (values.length - 1);
  }

  async function measureLatency() {
    setPhase('ping', 'active', 'RUNNING');
    setActiveMetric('ping');
    elements.measurementTitle.textContent = 'Measuring latency…';
    elements.progressCaption.textContent = 'Step 1 of 3 · checking response time';
    announce('Measuring latency and jitter.');

    const samples = [];
    for (let index = 0; index < PING_SAMPLES; index += 1) {
      const startedAt = performance.now();
      const response = await fetchTimed(
        '/api/ping',
        { cache: 'no-store', headers: { Accept: '*/*' } },
        5000,
      );
      if (!response.ok) throw new Error('The latency check did not complete.');
      samples.push(performance.now() - startedAt);
      setMetric('ping', median(samples));
      if (samples.length > 1) setMetric('jitter', meanAbsoluteJitter(samples));
    }

    const ping = median(samples);
    const jitter = meanAbsoluteJitter(samples);
    setMetric('ping', ping, { complete: true });
    setMetric('jitter', jitter);
    setPhase('ping', 'done', 'DONE');
    return { ping, jitter };
  }

  async function downloadWorker(context, workerId) {
    const minChunkBytes = Math.min(MIN_DOWNLOAD_CHUNK_BYTES, context.maxChunkBytes);
    let chunkBytes = Math.min(INITIAL_DOWNLOAD_CHUNK_BYTES, context.maxChunkBytes);
    let requestSequence = 0;

    while (!context.controller.signal.aborted && performance.now() < context.deadline) {
      let reader;
      let requestBytes = 0;
      const requestStartedAt = performance.now();
      const nonce = `${context.requestNonce}-${workerId}-${requestSequence}`;
      requestSequence += 1;
      try {
        const response = await fetch(`/api/download?bytes=${chunkBytes}&nonce=${nonce}`, {
          cache: 'no-store',
          headers: { Accept: 'application/octet-stream' },
          signal: context.controller.signal,
        });
        if (!response.ok || !response.body) {
          context.failures += 1;
          return;
        }
        reader = response.body.getReader();
        while (!context.controller.signal.aborted) {
          const chunk = await reader.read();
          if (chunk.done) break;
          if (chunk.value) {
            const receivedBytes = chunk.value.byteLength;
            requestBytes += receivedBytes;
            context.bytes += receivedBytes;
          }
        }
      } catch (error) {
        if (!context.controller.signal.aborted && error.name !== 'AbortError') context.failures += 1;
        return;
      } finally {
        if (reader) {
          try {
            await reader.cancel();
          } catch (_error) {
            // A canceled stream is expected when the measurement window ends.
          }
          try {
            reader.releaseLock();
          } catch (_error) {
            // The stream may already have been released after a network error.
          }
        }
      }

      if (requestBytes > 0) {
        const elapsedSeconds = Math.max(0.001, (performance.now() - requestStartedAt) / 1000);
        const observedBytesPerSecond = requestBytes / elapsedSeconds;
        chunkBytes = Math.max(
          minChunkBytes,
          Math.min(context.maxChunkBytes, Math.round(observedBytesPerSecond * 0.8)),
        );
      }
    }
  }

  async function measureDownload() {
    setPhase('download', 'active', 'RUNNING');
    setActiveMetric('download');
    elements.measurementTitle.textContent = 'Measuring download…';
    elements.progressCaption.textContent = 'Step 2 of 3 · receiving data from your server';
    announce('Latency measured. Measuring download speed.');

    const controller = new AbortController();
    const startedAt = performance.now();
    const context = {
      controller,
      deadline: startedAt + TEST_DURATION_MS,
      bytes: 0,
      failures: 0,
      maxChunkBytes: Math.max(1024, Math.min(MAX_DOWNLOAD_CHUNK_BYTES, serverConfig.maxDownloadBytes)),
      requestNonce: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`,
    };
    const stopTimer = window.setTimeout(() => controller.abort(), TEST_DURATION_MS);
    const progressTimer = window.setInterval(() => {
      const seconds = Math.max(0.05, (performance.now() - startedAt) / 1000);
      const currentMbps = (context.bytes * 8) / (seconds * 1_000_000);
      setMetric('download', currentMbps);
      setGauge(currentMbps, `Downloading at ${formatMbps(currentMbps)} megabits per second`);
    }, 160);

    try {
      await Promise.all(
        Array.from({ length: Math.min(4, serverConfig.parallelStreams || 4) }, (_unused, workerId) =>
          downloadWorker(context, workerId),
        ),
      );
    } finally {
      window.clearTimeout(stopTimer);
      window.clearInterval(progressTimer);
      controller.abort();
    }

    if (context.bytes < 1) throw new Error('No download data was received. Check that the server is reachable and try again.');
    const elapsedSeconds = Math.max(0.05, Math.min(TEST_DURATION_MS, performance.now() - startedAt) / 1000);
    const speedMbps = (context.bytes * 8) / (elapsedSeconds * 1_000_000);
    setMetric('download', speedMbps, { complete: true });
    setGauge(speedMbps, `Download speed ${formatMbps(speedMbps)} megabits per second`);
    setPhase('download', 'done', 'DONE');
    return speedMbps;
  }

  async function uploadWorker(context) {
    const minChunkBytes = Math.min(INITIAL_UPLOAD_BYTES, context.maxChunkBytes);
    let chunkBytes = minChunkBytes;
    let payload = null;
    let payloadSize = 0;

    while (!context.controller.signal.aborted && performance.now() < context.deadline) {
      if (payloadSize !== chunkBytes) {
        payload = new Uint8Array(chunkBytes);
        payload.fill(0xa5);
        payloadSize = chunkBytes;
      }
      const requestStartedAt = performance.now();
      try {
        const response = await fetch('/api/upload', {
          method: 'POST',
          cache: 'no-store',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: payload,
          signal: context.controller.signal,
        });
        if (!response.ok) {
          context.failures += 1;
          return;
        }
        const finishedAt = performance.now();
        context.bytes += chunkBytes;
        const requestSeconds = Math.max(0.001, (finishedAt - requestStartedAt) / 1000);
        const observedBytesPerSecond = chunkBytes / requestSeconds;
        chunkBytes = Math.max(
          minChunkBytes,
          Math.min(context.maxChunkBytes, Math.round(observedBytesPerSecond * 0.8)),
        );
      } catch (error) {
        if (!context.controller.signal.aborted && error.name !== 'AbortError') context.failures += 1;
        return;
      }
    }
  }

  async function measureUpload() {
    setPhase('upload', 'active', 'RUNNING');
    setActiveMetric('upload');
    elements.measurementTitle.textContent = 'Measuring upload…';
    elements.progressCaption.textContent = 'Step 3 of 3 · sending data to your server';
    announce('Download measured. Measuring upload speed.');

    const controller = new AbortController();
    const startedAt = performance.now();
    const context = {
      controller,
      deadline: startedAt + TEST_DURATION_MS,
      bytes: 0,
      failures: 0,
      maxChunkBytes: Math.max(1024, Math.min(MAX_UPLOAD_CHUNK_BYTES, serverConfig.maxUploadBytes)),
    };
    const stopTimer = window.setTimeout(() => controller.abort(), TEST_DURATION_MS);
    const progressTimer = window.setInterval(() => {
      const seconds = Math.max(0.05, (performance.now() - startedAt) / 1000);
      const currentMbps = (context.bytes * 8) / (seconds * 1_000_000);
      setMetric('upload', currentMbps);
      setGauge(currentMbps, `Uploading at ${formatMbps(currentMbps)} megabits per second`);
    }, 160);

    try {
      await Promise.all(Array.from({ length: Math.min(4, serverConfig.parallelStreams || 4) }, () => uploadWorker(context)));
    } finally {
      window.clearTimeout(stopTimer);
      window.clearInterval(progressTimer);
      controller.abort();
    }

    if (context.bytes < 1) throw new Error('No upload data was confirmed. Check the server settings and try again.');
    const elapsedSeconds = Math.max(0.05, Math.min(TEST_DURATION_MS, performance.now() - startedAt) / 1000);
    const speedMbps = (context.bytes * 8) / (elapsedSeconds * 1_000_000);
    setMetric('upload', speedMbps, { complete: true });
    setGauge(speedMbps, `Upload speed ${formatMbps(speedMbps)} megabits per second`);
    setPhase('upload', 'done', 'DONE');
    return speedMbps;
  }

  function resetForTest() {
    hideError();
    lastResult = null;
    elements.copyButton.disabled = true;
    elements.copyLabel.textContent = 'Copy';
    elements.ping.textContent = '—';
    elements.jitter.textContent = '—';
    elements.download.textContent = '—';
    elements.upload.textContent = '—';
    elements.downloadFootnote.textContent = 'Getting data';
    elements.uploadFootnote.textContent = 'Sending data';
    elements.gaugeUnit.textContent = 'Mbps';
    setGauge(0, 'Speed test in progress');
    Object.entries(phaseElements).forEach(([name]) => setPhase(name, 'pending', 'READY'));
    Object.values(metricCards).forEach((card) => card.classList.remove('is-active', 'is-complete'));
  }

  async function runTest() {
    if (testRunning) return;
    testRunning = true;
    elements.start.disabled = true;
    if (!serverConfig) {
      elements.buttonLabel.textContent = 'CONNECTING';
      const connected = await connectToServer({ showFailure: true });
      if (!connected) {
        testRunning = false;
        elements.start.disabled = false;
        elements.buttonLabel.textContent = 'RETRY CONNECTION';
        return;
      }
    }

    elements.start.disabled = true;
    elements.start.classList.add('is-running');
    elements.buttonLabel.textContent = 'TESTING';
    elements.testHint.textContent = 'Keep this tab open while we measure.';
    setState('testing', 'TESTING', 'Preparing your test…');
    resetForTest();

    try {
      const latency = await measureLatency();
      const download = await measureDownload();
      const upload = await measureUpload();
      lastResult = { ...latency, download, upload };
      setGaugeMaximumForBandwidth(Math.max(download, upload));
      setGauge(upload, `Upload speed ${formatMbps(upload)} megabits per second`);
      setState('complete', 'COMPLETE', 'Test complete');
      elements.progressCaption.textContent = 'Complete · your latest results are ready';
      elements.testHint.textContent = 'Results are shown for this session only.';
      elements.buttonLabel.textContent = 'RUN AGAIN';
      elements.copyButton.disabled = false;
      announce(`Test complete. Download ${formatMbps(download)} megabits per second, upload ${formatMbps(upload)} megabits per second, ping ${formatNumber(latency.ping, 1)} milliseconds.`);
    } catch (_error) {
      if (phaseElements.download.dataset.phase === 'active') elements.downloadFootnote.textContent = 'Not measured';
      if (phaseElements.upload.dataset.phase === 'active') elements.uploadFootnote.textContent = 'Not measured';
      setState('error', 'TEST FAILED', 'We couldn’t finish the test');
      elements.testHint.textContent = 'Your results were not saved. You can try again.';
      elements.buttonLabel.textContent = serverConfig ? 'TRY AGAIN' : 'RETRY CONNECTION';
      showError(_error instanceof Error ? _error.message : 'The test could not finish. Check your connection and try again.');
    } finally {
      testRunning = false;
      elements.start.disabled = false;
      elements.start.classList.remove('is-running');
    }
  }

  async function copyResults() {
    if (!lastResult) return;
    const text = [
      'NetSpeed results',
      `Download: ${formatMbps(lastResult.download)} Mbps`,
      `Upload: ${formatMbps(lastResult.upload)} Mbps`,
      `Ping: ${formatNumber(lastResult.ping, 1)} ms`,
      `Jitter: ${formatNumber(lastResult.jitter, 1)} ms`,
      `Server: ${serverConfig ? serverConfig.name : 'Self-hosted server'}`,
    ].join('\n');

    let copied = false;
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch (_error) {
        // Fall back for browsers that expose Clipboard API but deny permission.
      }
    }
    if (!copied) {
      const temporary = document.createElement('textarea');
      temporary.value = text;
      temporary.setAttribute('readonly', '');
      temporary.className = 'clipboard-fallback';
      document.body.appendChild(temporary);
      temporary.select();
      try {
        copied = document.execCommand('copy');
      } catch (_error) {
        copied = false;
      }
      temporary.remove();
    }
    if (copied) {
      elements.copyLabel.textContent = 'Copied';
      announce('Results copied to the clipboard.');
    } else {
      elements.copyLabel.textContent = 'Copy unavailable';
      announce('Unable to copy results. Select the results and copy them manually.');
    }

    window.clearTimeout(copyResetTimer);
    copyResetTimer = window.setTimeout(() => {
      elements.copyLabel.textContent = 'Copy';
    }, 1800);
  }

  elements.start.addEventListener('click', runTest);
  elements.copyButton.addEventListener('click', copyResults);
  elements.dismissError.addEventListener('click', hideError);
  elements.gaugeProgress.setAttribute('stroke-dashoffset', String(GAUGE_ARC_LENGTH));
  connectToServer({ showFailure: true });
})();
