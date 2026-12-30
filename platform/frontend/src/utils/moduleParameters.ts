// Module params are a flat name/value bag. Keep the credential suffixes aligned
// with app/core/param_secrets.py even on admin pages receiving unredacted data.
export function isSecretField(key: string) {
  return /(api_key|apikey|api_token|access_token|secret|password)$/i.test(key)
}

export function paramText(key: string, value: unknown): string {
  if (value == null || value === '') return '—'
  if (isSecretField(key)) return '••••••••'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

// Keep invalid edits in the draft so preview/save cannot silently reuse a
// previous valid template. The server validates the object and its mappings.
export function jsonObjectInput(text: string): Record<string, unknown> | string {
  try {
    const value = JSON.parse(text)
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
  } catch {
    // The user may still be editing the JSON.
  }
  return text
}

// Pydantic Optional[list[int]] stores items under an anyOf branch. BFCL
// requires JSON integers. Keep invalid input intact for server validation.
export function arrayInput(text: string, schema: Record<string, any>) {
  const items = schema.items ?? schema.anyOf?.find((s: any) => s.type === 'array')?.items
  const parts = text.split('\n').map(s => s.trim()).filter(Boolean)
  if (!parts.length && schema.anyOf?.some((s: any) => s.type === 'null')) return null
  if (items?.type === 'integer') {
    return parts.map(p => /^-?[0-9]+$/.test(p) && Number.isSafeInteger(Number(p)) ? Number(p) : p)
  }
  return parts
}
