// Never show FastAPI's raw validation objects; their input may contain secrets.
export function errorDetail(error: unknown, fallback: string) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string') return detail || fallback
  if (!Array.isArray(detail)) return fallback
  return detail.map(d => typeof d?.msg === 'string' ? d.msg : '').filter(Boolean).join(' · ') || fallback
}

// Handle both current and older servers. A 422 may contain credentials in
// input, context or even the validator's message. Translate only known fields.
export function authError(error: unknown, t: (key: string) => string, fallback: string) {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })?.response
  const detail = response?.data?.detail
  if (!Array.isArray(detail)) {
    return response?.status === 422 ? t('auth.validation.generic') : errorDetail(error, fallback)
  }
  const messages = new Set<string>()
  for (const issue of detail) {
    if (issue?.loc?.[0] !== 'body') continue
    switch (issue.loc[1]) {
      case 'email': messages.add(t('auth.validation.email')); break
      case 'username': messages.add(t('auth.validation.username')); break
      case 'name': messages.add(t('auth.validation.keyName')); break
      case 'token': messages.add(t('auth.reset.invalidToken')); break
      case 'new_password':
      case 'password':
        if (issue.type === 'string_too_short' || issue.type === 'string_too_long') {
          messages.add(t('auth.validation.passwordLength'))
          break
        }
        messages.add(t('auth.validation.password'))
        break
      case 'current_password': messages.add(t('auth.validation.password')); break
    }
  }
  return [...messages].join(' ') || t('auth.validation.generic')
}
