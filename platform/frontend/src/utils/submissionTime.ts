// Submission and run timestamps are stored in UTC. Offset-free API timestamps
// would otherwise be parsed as browser-local time, including DST transitions.
export function submissionDate(iso: string) {
  const naive = /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?$/.test(iso)
  return new Date(naive ? iso.replace(' ', 'T') + 'Z' : iso)
}

export function formatDate(iso: string) {
  const date = submissionDate(iso)
  return Number.isFinite(date.getTime()) ? date.toLocaleString(undefined, { timeZoneName: 'short' }) : '—'
}

export function formatEndDate(iso: string, submittedIso: string) {
  const end = submissionDate(iso)
  if (end.toDateString() === submissionDate(submittedIso).toDateString()) {
    return end.toLocaleTimeString(undefined, { timeZoneName: 'short' })
  }
  return formatDate(iso)
}
