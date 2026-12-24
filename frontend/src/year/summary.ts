/** Ответ /api/year-summary. Имена приходят, только если человек их включил. */
export interface YearSummary {
  year: number
  total: number
  previous_total: number
  days: number[]
  active_days: number
  months: number[]
  weekdays: number[]
  hours: number[]
  peak_day: { date: string; messages: number } | null
  streak: { days: number; from: string; to: string } | null
  chats: number
  people: { messages: number; share: number; is_group: boolean; name: string | null }[]
  names_included: boolean
  media: Record<string, number>
  emoji: { emoji: string; count: number }[]
  characters: number
  book_pages: number
  sources: { label: string; messages: number }[]
}

export interface YearSummaryResponse {
  years: { year: number; messages: number }[]
  summary: YearSummary | null
}
