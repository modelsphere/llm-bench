import test from 'node:test'
import assert from 'node:assert/strict'
import { submissionDate, formatDate, formatEndDate } from '../src/utils/submissionTime.ts'

test('offset-free timestamps from LLMBench are UTC and explicit offsets remain authoritative', () => {
  const previous = process.env.TZ
  try {
    process.env.TZ = 'Asia/Singapore'
    const expected = '2026-12-27T17:50:11.123Z'
    for (const time of ['2026-12-27T17:50:11.123456', '2026-12-27 17:50:11.123', expected,
      '2026-12-28T01:50:11.123+08:00']) {
      assert.equal(submissionDate(time).toISOString(), expected)
      assert.equal(submissionDate(time).getDate(), 28)
    }
    // A key can be used immediately. Creation is offset-free and last use is offset-aware.
    assert.equal(formatDate('2026-12-27T17:50:11'), formatDate('2026-12-27T17:50:11+00:00'))
    assert.equal(formatDate('invalid'), '—')
    const localMidnight = '2026-12-27T16:00:00'
    assert.equal(formatEndDate(localMidnight, '2026-12-27T15:59:00'), formatDate(localMidnight))

    process.env.TZ = 'America/New_York'
    const start = submissionDate('2026-03-08T01:59:59')
    const end = submissionDate('2026-03-08T03:00:01')
    assert.equal((end - start) / 1000, 3602)
  } finally {
    if (previous === undefined) delete process.env.TZ
    else process.env.TZ = previous
  }
})
