// Accept the same internal path through both sign-in and registration.
// Vue Router passes repeated parameters as arrays.
export function returnPath(value: unknown): string | undefined {
  return typeof value === 'string' && /^\/(?![/\\])/.test(value) && !/[\t\n\r]/.test(value)
    ? value
    : undefined
}
