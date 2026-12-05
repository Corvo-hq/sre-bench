'use strict';

const charge = require('/usr/src/app/charge.js');
const { trace } = require('/usr/src/app/node_modules/@opentelemetry/api');
const upstreamCharge = charge.charge;

charge.charge = async function chargeThroughMock(request) {
  const activeSpan = trace.getActiveSpan();
  const key = activeSpan?.spanContext().traceId;
  const receipt = await upstreamCharge(request);
  const response = await fetch('http://payment-mock:8080/charge', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      key: key || receipt.transactionId,
      transactionId: receipt.transactionId,
    }),
    signal: AbortSignal.timeout(2000),
  });
  if (!response.ok) {
    throw new Error(`Payment mock returned HTTP ${response.status}`);
  }
  const saved = await response.json();
  activeSpan?.setAttribute('srebench.payment.id', saved.transactionId);
  return saved;
};
