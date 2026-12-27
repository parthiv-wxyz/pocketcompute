package com.pocketcompute.androidworker.auth

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.security.KeyStore
import java.security.SecureRandom
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

enum class WorkerAuthState {
    UNPAIRED,
    PAIRING_PENDING,
    PAIRING_REJECTED,
    PAIRED,
    AUTHENTICATING,
    AUTHENTICATED,
    SESSION_EXPIRED,
    ACCESS_REVOKED,
}

data class WorkerCredentials(
    val nodeId: String,
    val requestId: String? = null,
    val claimToken: String? = null,
    val sessionId: String? = null,
    val accessToken: String? = null,
    val sessionExpiresAt: String? = null,
    val pairingStatus: String? = null,
    val coordinatorPublicKeySpkiB64: String? = null,
    val coordinatorFingerprintSha256: String? = null,
    val pendingRenewalKey: String? = null,
    val pendingRenewalTokenHash: String? = null,
) {
    override fun toString(): String =
        "WorkerCredentials(nodeId=$nodeId, requestId=$requestId, " +
            "claimToken=${if (claimToken != null) "<redacted>" else "null"}, " +
            "sessionId=$sessionId, " +
            "accessToken=${if (accessToken != null) "<redacted>" else "null"}, " +
            "sessionExpiresAt=$sessionExpiresAt, pairingStatus=$pairingStatus, " +
            "coordinatorFingerprintSha256=$coordinatorFingerprintSha256, " +
            "pendingRenewalKey=${if (pendingRenewalKey != null) "<redacted>" else "null"})"
}

interface CredentialStore {
    fun getOrCreateNodeId(): String
    fun load(): WorkerCredentials
    fun save(credentials: WorkerCredentials)
    fun clearPairing()
    fun clearSession()
}

internal fun generateRandomNodeId(random: SecureRandom = SecureRandom()): String {
    val bytes = ByteArray(16)
    random.nextBytes(bytes)
    return buildString(8 + bytes.size * 2) {
        append("android-")
        for (byte in bytes) {
            val value = byte.toInt() and 0xFF
            append(HEX_CHARS[value ushr 4])
            append(HEX_CHARS[value and 0x0F])
        }
    }
}

private const val HEX_CHARS = "0123456789abcdef"
private val NODE_ID_PATTERN = Regex("^[A-Za-z0-9_.:-]{1,128}$")

internal fun validateNodeId(nodeId: String): String {
    require(NODE_ID_PATTERN.matches(nodeId)) { "Invalid nodeId format" }
    return nodeId
}

class InMemoryCredentialStore(
    initialNodeId: String? = null,
    random: SecureRandom = SecureRandom(),
) : CredentialStore {
    private val lock = Any()
    private val randomNodeId: String =
        if (initialNodeId != null) validateNodeId(initialNodeId) else generateRandomNodeId(random)
    private var credentials = WorkerCredentials(nodeId = randomNodeId)

    override fun getOrCreateNodeId(): String = synchronized(lock) {
        credentials.nodeId
    }

    override fun load(): WorkerCredentials = synchronized(lock) {
        credentials
    }

    override fun save(credentials: WorkerCredentials) {
        val validated = validateNodeId(credentials.nodeId)
        synchronized(lock) {
            this.credentials = credentials.copy(nodeId = validated)
        }
    }

    override fun clearPairing() {
        synchronized(lock) {
            credentials = credentials.copy(
                requestId = null,
                claimToken = null,
                pairingStatus = null,
            )
        }
    }

    override fun clearSession() {
        synchronized(lock) {
            credentials = credentials.copy(
                sessionId = null,
                accessToken = null,
                sessionExpiresAt = null,
                pendingRenewalKey = null,
                pendingRenewalTokenHash = null,
            )
        }
    }
}

class AndroidKeystoreCredentialStore(
    context: Context,
) : CredentialStore {
    private val lock = Any()
    private val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val random = SecureRandom()

    override fun getOrCreateNodeId(): String = synchronized(lock) {
        getOrCreateNodeIdLocked()
    }

    override fun load(): WorkerCredentials = synchronized(lock) {
        loadCredentialsFromStore(
            nodeId = getOrCreateNodeIdLocked(),
            readString = { key -> prefs.getString(key, null) },
            removeKeys = { keys ->
                val editor = prefs.edit()
                for (key in keys) {
                    editor.remove(key)
                }
                editor.apply()
            },
            decryptValue = ::decrypt,
        )
    }

    override fun save(credentials: WorkerCredentials) {
        val validatedNodeId = validateNodeId(credentials.nodeId)
        synchronized(lock) {
            val encryptedClaimToken = credentials.claimToken?.let {
                encrypt(it) ?: throw IllegalStateException("Failed to encrypt worker credential")
            }
            val encryptedAccessToken = credentials.accessToken?.let {
                encrypt(it) ?: throw IllegalStateException("Failed to encrypt worker credential")
            }
            val editor = prefs.edit()
            editor.putString(KEY_NODE_ID, validatedNodeId)
            putOrRemoveString(editor, KEY_REQUEST_ID, credentials.requestId)
            putOrRemoveString(editor, KEY_CLAIM_TOKEN, encryptedClaimToken)
            putOrRemoveString(editor, KEY_SESSION_ID, credentials.sessionId)
            putOrRemoveString(editor, KEY_ACCESS_TOKEN, encryptedAccessToken)
            putOrRemoveString(editor, KEY_SESSION_EXPIRES_AT, credentials.sessionExpiresAt)
            putOrRemoveString(editor, KEY_PAIRING_STATUS, credentials.pairingStatus)
            putOrRemoveString(editor, KEY_COORDINATOR_PUBLIC_KEY_SPKI_B64, credentials.coordinatorPublicKeySpkiB64)
            putOrRemoveString(editor, KEY_COORDINATOR_FINGERPRINT_SHA256, credentials.coordinatorFingerprintSha256)
            putOrRemoveString(editor, KEY_PENDING_RENEWAL_KEY, credentials.pendingRenewalKey)
            putOrRemoveString(editor, KEY_PENDING_RENEWAL_TOKEN_HASH, credentials.pendingRenewalTokenHash)
            editor.commit()
        }
    }

    override fun clearPairing() {
        synchronized(lock) {
            prefs.edit()
                .remove(KEY_REQUEST_ID)
                .remove(KEY_CLAIM_TOKEN)
                .remove(KEY_PAIRING_STATUS)
                .commit()
        }
    }

    override fun clearSession() {
        synchronized(lock) {
            prefs.edit()
                .remove(KEY_SESSION_ID)
                .remove(KEY_ACCESS_TOKEN)
                .remove(KEY_SESSION_EXPIRES_AT)
                .remove(KEY_PENDING_RENEWAL_KEY)
                .remove(KEY_PENDING_RENEWAL_TOKEN_HASH)
                .commit()
        }
    }

    private fun getOrCreateNodeIdLocked(): String {
        val existing = prefs.getString(KEY_NODE_ID, null)
        if (existing != null && NODE_ID_PATTERN.matches(existing)) {
            return existing
        }
        val generated = generateRandomNodeId(random)
        prefs.edit().putString(KEY_NODE_ID, generated).apply()
        return generated
    }

    private fun putOrRemoveString(
        editor: android.content.SharedPreferences.Editor,
        key: String,
        value: String?,
    ) {
        if (value == null) {
            editor.remove(key)
        } else {
            editor.putString(key, value)
        }
    }

    private fun getOrCreateSecretKey(): SecretKey {
        val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = keyStore.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(AES_KEY_SIZE_BITS)
            .setRandomizedEncryptionRequired(true)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    private fun encrypt(plaintext: String): String? {
        return try {
            val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, getOrCreateSecretKey())
            val iv = cipher.iv
            if (iv == null || iv.size != GCM_IV_LENGTH_BYTES) {
                return null
            }
            val ciphertext = cipher.doFinal(plaintext.toByteArray(Charsets.UTF_8))
            val combined = ByteArray(iv.size + ciphertext.size)
            System.arraycopy(iv, 0, combined, 0, iv.size)
            System.arraycopy(ciphertext, 0, combined, iv.size, ciphertext.size)
            Base64.getEncoder().encodeToString(combined)
        } catch (_: Exception) {
            null
        }
    }

    private fun decrypt(encoded: String): String? {
        return try {
            val combined = Base64.getDecoder().decode(encoded)
            if (combined.size <= GCM_IV_LENGTH_BYTES) {
                return null
            }
            val iv = combined.copyOfRange(0, GCM_IV_LENGTH_BYTES)
            val ciphertext = combined.copyOfRange(GCM_IV_LENGTH_BYTES, combined.size)
            val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
            val spec = GCMParameterSpec(GCM_TAG_LENGTH_BITS, iv)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateSecretKey(), spec)
            String(cipher.doFinal(ciphertext), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        internal const val KEY_ALIAS = "pocketcompute_worker_creds_v1"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val AES_GCM_TRANSFORMATION = "AES/GCM/NoPadding"
        private const val AES_KEY_SIZE_BITS = 256
        private const val GCM_IV_LENGTH_BYTES = 12
        private const val GCM_TAG_LENGTH_BITS = 128

        private const val PREFS_NAME = "pocketcompute_worker_credentials"
        internal const val KEY_NODE_ID = "node_id"
        internal const val KEY_REQUEST_ID = "request_id"
        internal const val KEY_CLAIM_TOKEN = "claim_token_enc"
        internal const val KEY_SESSION_ID = "session_id"
        internal const val KEY_ACCESS_TOKEN = "access_token_enc"
        internal const val KEY_SESSION_EXPIRES_AT = "session_expires_at"
        internal const val KEY_PAIRING_STATUS = "pairing_status"
        internal const val KEY_COORDINATOR_PUBLIC_KEY_SPKI_B64 = "coordinator_public_key_spki_b64"
        internal const val KEY_COORDINATOR_FINGERPRINT_SHA256 = "coordinator_fingerprint_sha256"
        internal const val KEY_PENDING_RENEWAL_KEY = "pending_renewal_key"
        internal const val KEY_PENDING_RENEWAL_TOKEN_HASH = "pending_renewal_token_hash"

        internal fun loadCredentialsFromStore(
            nodeId: String,
            readString: (String) -> String?,
            removeKeys: (List<String>) -> Unit,
            decryptValue: (String) -> String?,
        ): WorkerCredentials {
            val keysToRemove = mutableListOf<String>()
            val encodedClaimToken = readString(KEY_CLAIM_TOKEN)
            val claimToken = encodedClaimToken?.let { decryptValue(it) }
            if (encodedClaimToken != null && claimToken == null) {
                keysToRemove += KEY_CLAIM_TOKEN
                keysToRemove += KEY_REQUEST_ID
                keysToRemove += KEY_PAIRING_STATUS
            }
            val encodedAccessToken = readString(KEY_ACCESS_TOKEN)
            val accessToken = encodedAccessToken?.let { decryptValue(it) }
            val accessTokenMissingOrCorrupt = encodedAccessToken == null || accessToken == null
            if (encodedAccessToken != null && accessToken == null) {
                keysToRemove += KEY_ACCESS_TOKEN
            }
            if (accessTokenMissingOrCorrupt) {
                if (readString(KEY_SESSION_ID) != null) keysToRemove += KEY_SESSION_ID
                if (readString(KEY_SESSION_EXPIRES_AT) != null) keysToRemove += KEY_SESSION_EXPIRES_AT
                if (readString(KEY_PENDING_RENEWAL_KEY) != null) keysToRemove += KEY_PENDING_RENEWAL_KEY
                if (readString(KEY_PENDING_RENEWAL_TOKEN_HASH) != null) keysToRemove += KEY_PENDING_RENEWAL_TOKEN_HASH
            }
            if (keysToRemove.isNotEmpty()) {
                removeKeys(keysToRemove)
            }
            return WorkerCredentials(
                nodeId = nodeId,
                requestId = readString(KEY_REQUEST_ID),
                claimToken = claimToken,
                sessionId = if (accessTokenMissingOrCorrupt) null else readString(KEY_SESSION_ID),
                accessToken = accessToken,
                sessionExpiresAt = if (accessTokenMissingOrCorrupt) null else readString(KEY_SESSION_EXPIRES_AT),
                pairingStatus = readString(KEY_PAIRING_STATUS),
                coordinatorPublicKeySpkiB64 = readString(KEY_COORDINATOR_PUBLIC_KEY_SPKI_B64),
                coordinatorFingerprintSha256 = readString(KEY_COORDINATOR_FINGERPRINT_SHA256),
                pendingRenewalKey = if (accessTokenMissingOrCorrupt) null else readString(KEY_PENDING_RENEWAL_KEY),
                pendingRenewalTokenHash = if (accessTokenMissingOrCorrupt) null else readString(KEY_PENDING_RENEWAL_TOKEN_HASH),
            )
        }
    }
}
