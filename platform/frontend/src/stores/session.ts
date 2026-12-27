import { ref } from 'vue'

// This tab owns the identity it rendered. A different storage value belongs
// to another tab, even before the browser delivers the storage event.
export const tabToken = ref(localStorage.getItem('token'))

export function currentSession() {
  return tabToken.value === localStorage.getItem('token')
}
