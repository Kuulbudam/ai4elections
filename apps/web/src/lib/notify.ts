import { api } from './api'

type Notice = { sent: boolean; reason: string | null }

/** Email a member that they were added (and their area, if given). Never throws: returns a line to show. */
export async function notifyMember(orgId: string, userId: string, assignmentId?: string): Promise<string> {
  try {
    const r = await api<Notice>(
      'POST',
      '/members/notify',
      { org_id: orgId, user_id: userId, ...(assignmentId ? { assignment_id: assignmentId } : {}) },
      { 'Idempotency-Key': crypto.randomUUID() },
    )
    if (r.sent) return 'We emailed them to let them know.'
    if (r.reason === 'not_configured') return 'Email is not set up yet, so let them know yourself.'
    if (r.reason === 'rate_limited') return 'They were emailed a moment ago, so no new email was sent.'
    return 'The email could not be sent, so let them know yourself.'
  } catch {
    return 'The email could not be sent, so let them know yourself.'
  }
}
