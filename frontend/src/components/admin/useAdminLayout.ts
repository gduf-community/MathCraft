import { useSyncExternalStore } from 'react'

const compact = window.matchMedia('(height < 700px)')
const standard = window.matchMedia('(height < 900px)')

function subscribe(onChange: () => void) {
  const queries = [compact, standard]
  queries.forEach(query => query.addEventListener('change', onChange))
  return () => queries.forEach(query => query.removeEventListener('change', onChange))
}

function density() {
  return compact.matches ? 'compact' : standard.matches ? 'standard' : 'spacious'
}

export function useAdminLayout() {
  const mode = useSyncExternalStore(subscribe, density)
  return {
    compact: mode === 'compact',
    spacious: mode === 'spacious',
    headerHeight: mode === 'spacious' ? 62 : mode === 'standard' ? 56 : 52,
    sidebarWidth: mode === 'compact' ? 200 : 216,
  }
}
