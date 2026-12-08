import { z } from 'zod'

/**
 * Mirrors the backend policy (app/core/passwords.py) so users see problems before
 * submitting. The API enforces the same rules and remains authoritative.
 */
export const PASSWORD_MIN_LENGTH = 8
export const PASSWORD_MAX_BYTES = 72

export const newPasswordSchema = z
  .string()
  .min(PASSWORD_MIN_LENGTH, { message: `Password must be at least ${PASSWORD_MIN_LENGTH} characters` })
  .refine((value) => new TextEncoder().encode(value).length <= PASSWORD_MAX_BYTES, {
    message: `Password must be at most ${PASSWORD_MAX_BYTES} bytes`,
  })
  .refine((value) => /[A-Za-z]/.test(value), { message: 'Password must contain at least one letter' })
  .refine((value) => /\d/.test(value), { message: 'Password must contain at least one number' })
  .refine((value) => value.trim() === value, { message: 'Password must not start or end with spaces' })

export const PASSWORD_HINT = 'At least 8 characters, including a letter and a number.'
