import { describe, expect, it } from 'vitest'
import { isPhoneSourcedMessage, PHONE_CLIENT_SOURCE } from '@/lib/message-source'

describe('isPhoneSourcedMessage', () => {
  it('recognises a persisted user row stamped by the phone bridge', () => {
    expect(isPhoneSourcedMessage({
      role: 'user',
      metadata: { client_source: 'phone', request_snapshot: {} },
    })).toBe(true)
    expect(PHONE_CLIENT_SOURCE).toBe('phone')
  })

  it('leaves assistant rows, other sources and legacy rows unmarked', () => {
    expect(isPhoneSourcedMessage({ role: 'assistant', metadata: { client_source: 'phone' } })).toBe(false)
    expect(isPhoneSourcedMessage({ role: 'user', metadata: { client_source: 'desktop' } })).toBe(false)
    expect(isPhoneSourcedMessage({ role: 'user', metadata: { client_submission_id: 'sub-1' } })).toBe(false)
    expect(isPhoneSourcedMessage({ role: 'user', metadata: {} })).toBe(false)
    expect(isPhoneSourcedMessage({ role: 'user' })).toBe(false)
    expect(isPhoneSourcedMessage(null)).toBe(false)
    expect(isPhoneSourcedMessage(undefined)).toBe(false)
  })
})
