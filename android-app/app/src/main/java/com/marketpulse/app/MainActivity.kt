package com.marketpulse.app

import android.annotation.SuppressLint
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.view.View
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout

class MainActivity : AppCompatActivity() {

    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var webView: WebView
    private lateinit var topProgress: ProgressBar
    private lateinit var statusOverlay: LinearLayout
    private lateinit var statusText: TextView
    private lateinit var retryButton: Button
    private lateinit var configUrlButton: Button

    private val mainHandler = Handler(Looper.getMainLooper())
    private var autoRetryRunnable: Runnable? = null
    private var showProgressRunnable: Runnable? = null
    private var slowLoadRunnable: Runnable? = null
    private var hasMainFrameError = false
    private var hasCommittedPage = false
    private var lastBackPressMs = 0L
    private var currentServerUrl = ""

    private val prefs by lazy {
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        swipeRefresh = findViewById(R.id.swipeRefresh)
        webView = findViewById(R.id.webView)
        topProgress = findViewById(R.id.topProgress)
        statusOverlay = findViewById(R.id.statusOverlay)
        statusText = findViewById(R.id.statusText)
        retryButton = findViewById(R.id.retryButton)
        configUrlButton = findViewById(R.id.configUrlButton)

        setupSwipeRefresh()
        setupWebView()
        setupBackPress()

        retryButton.setOnClickListener {
            cancelAutoRetry()
            loadCurrentServer()
        }
        configUrlButton.setOnClickListener {
            cancelAutoRetry()
            showServerUrlDialog()
        }

        val savedUrl = prefs.getString(KEY_SERVER_URL, "")?.trim().orEmpty()
        currentServerUrl = if (savedUrl.isNotEmpty()) savedUrl else BuildConfig.DEFAULT_SERVER_URL.trim()

        if (currentServerUrl.isEmpty()) {
            showOverlay("尚未設定雲端伺服器網址。\n請輸入你的 MarketPulse HTTPS 網址。", showButtons = true)
            showServerUrlDialog()
        } else {
            loadCurrentServer()
        }
    }

    private fun setupSwipeRefresh() {
        swipeRefresh.setColorSchemeColors(Color.parseColor("#38BDF8"), Color.parseColor("#22C55E"))
        swipeRefresh.setProgressBackgroundColorSchemeColor(Color.parseColor("#111827"))
        swipeRefresh.setOnChildScrollUpCallback { _, _ -> webView.scrollY > 0 }
        swipeRefresh.setOnRefreshListener {
            cancelAutoRetry()
            if (currentServerUrl.isEmpty()) {
                swipeRefresh.isRefreshing = false
                showServerUrlDialog()
            } else {
                hasMainFrameError = false
                webView.reload()
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        webView.setBackgroundColor(Color.parseColor("#090D16"))
        with(webView.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            cacheMode = WebSettings.LOAD_DEFAULT
            loadWithOverviewMode = true
            useWideViewPort = true
            mediaPlaybackRequiresUserGesture = false
            userAgentString = "$userAgentString MarketPulseAndroid/1.0"
        }

        webView.webChromeClient = object : WebChromeClient() {}

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val scheme = uri.scheme?.lowercase().orEmpty()
                if (scheme != "http" && scheme != "https") {
                    return openExternal(uri)
                }
                val targetHost = uri.host?.lowercase().orEmpty()
                val serverHost = runCatching { Uri.parse(currentServerUrl).host?.lowercase().orEmpty() }.getOrDefault("")
                return if (serverHost.isNotEmpty() && targetHost == serverHost) {
                    false
                } else {
                    openExternal(uri)
                }
            }

            override fun onPageCommitVisible(view: WebView?, url: String?) {
                super.onPageCommitVisible(view, url)
                if (!hasMainFrameError && url != null && url != "about:blank") {
                    hasCommittedPage = true
                    cancelLoadTimers()
                    topProgress.visibility = View.GONE
                    statusOverlay.visibility = View.GONE
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                swipeRefresh.isRefreshing = false
                if (!hasMainFrameError && url != null && url != "about:blank") {
                    hasCommittedPage = true
                    cancelAutoRetry()
                    cancelLoadTimers()
                    topProgress.visibility = View.GONE
                    statusOverlay.visibility = View.GONE
                }
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?
            ) {
                super.onReceivedError(view, request, error)
                if (request?.isForMainFrame == true) {
                    hasMainFrameError = true
                    cancelLoadTimers()
                    topProgress.visibility = View.GONE
                    swipeRefresh.isRefreshing = false
                    showOverlay(
                        "目前無法連線至伺服器，可能正在喚醒中。\n將於 5 秒後自動重試…",
                        showButtons = true
                    )
                    scheduleAutoRetry()
                }
            }

            override fun onReceivedHttpError(
                view: WebView?,
                request: WebResourceRequest?,
                errorResponse: WebResourceResponse?
            ) {
                super.onReceivedHttpError(view, request, errorResponse)
                val status = errorResponse?.statusCode ?: return
                if (request?.isForMainFrame == true && status >= 500) {
                    hasMainFrameError = true
                    cancelLoadTimers()
                    topProgress.visibility = View.GONE
                    swipeRefresh.isRefreshing = false
                    showOverlay(
                        "雲端主機啟動中（HTTP $status）。\n將於 5 秒後自動重試…",
                        showButtons = true
                    )
                    scheduleAutoRetry()
                }
            }
        }
    }

    private fun setupBackPress() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) {
                    webView.goBack()
                    return
                }
                val now = System.currentTimeMillis()
                if (now - lastBackPressMs < 2000L) {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                } else {
                    lastBackPressMs = now
                    Toast.makeText(this@MainActivity, "再按一次返回鍵離開脈動行情", Toast.LENGTH_SHORT).show()
                }
            }
        })
    }

    private fun loadCurrentServer() {
        val normalized = normalizeUrl(currentServerUrl)
        if (normalized.isEmpty()) {
            showOverlay("網址格式不正確，請重新設定。", showButtons = true)
            return
        }
        currentServerUrl = normalized
        hasMainFrameError = false
        hasCommittedPage = false
        statusOverlay.visibility = View.GONE
        cancelLoadTimers()

        val progressTask = Runnable {
            if (!isFinishing && !isDestroyed && !hasCommittedPage && !hasMainFrameError) {
                topProgress.visibility = View.VISIBLE
            }
        }
        val slowTask = Runnable {
            if (!isFinishing && !isDestroyed && !hasCommittedPage && !hasMainFrameError) {
                showOverlay("雲端主機喚醒中，請稍候…", showButtons = true)
            }
        }
        showProgressRunnable = progressTask
        slowLoadRunnable = slowTask
        mainHandler.postDelayed(progressTask, 250L)
        mainHandler.postDelayed(slowTask, 9000L)

        prewarmServer(normalized)
        webView.loadUrl(normalized)
    }

    private fun prewarmServer(baseUrl: String) {
        Thread {
            runCatching {
                val url = java.net.URL("${baseUrl.trimEnd('/')}/api/health")
                val conn = (url.openConnection() as java.net.HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 8000
                    readTimeout = 8000
                    useCaches = false
                }
                conn.responseCode
                conn.disconnect()
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    private fun cancelLoadTimers() {
        showProgressRunnable?.let { mainHandler.removeCallbacks(it) }
        showProgressRunnable = null
        slowLoadRunnable?.let { mainHandler.removeCallbacks(it) }
        slowLoadRunnable = null
    }

    private fun showOverlay(message: String, showButtons: Boolean) {
        statusText.text = message
        retryButton.visibility = if (showButtons) View.VISIBLE else View.GONE
        configUrlButton.visibility = if (showButtons) View.VISIBLE else View.GONE
        statusOverlay.visibility = View.VISIBLE
    }

    private fun scheduleAutoRetry() {
        cancelAutoRetry()
        val task = Runnable {
            if (!isFinishing && !isDestroyed && currentServerUrl.isNotEmpty()) {
                loadCurrentServer()
            }
        }
        autoRetryRunnable = task
        mainHandler.postDelayed(task, 5000L)
    }

    private fun cancelAutoRetry() {
        autoRetryRunnable?.let { mainHandler.removeCallbacks(it) }
        autoRetryRunnable = null
    }

    private fun showServerUrlDialog() {
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            hint = "https://your-name-marketpulse.hf.space"
            setText(currentServerUrl)
            setPadding(48, 32, 48, 32)
        }

        AlertDialog.Builder(this)
            .setTitle("設定伺服器網址")
            .setMessage("輸入 MarketPulse 的雲端 HTTPS 網址或區網網址：")
            .setView(input)
            .setPositiveButton("儲存並連線") { _, _ ->
                val raw = input.text.toString().trim()
                val normalized = normalizeUrl(raw)
                if (normalized.isEmpty()) {
                    Toast.makeText(this, "請輸入有效的網址", Toast.LENGTH_SHORT).show()
                    showOverlay("網址格式不正確，請重新設定。", showButtons = true)
                } else {
                    currentServerUrl = normalized
                    prefs.edit().putString(KEY_SERVER_URL, normalized).apply()
                    loadCurrentServer()
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun normalizeUrl(raw: String): String {
        val trimmed = raw.trim().trimEnd('/')
        if (trimmed.isEmpty()) return ""
        val withScheme = if (trimmed.startsWith("http://", ignoreCase = true) || trimmed.startsWith("https://", ignoreCase = true)) {
            trimmed
        } else {
            "https://$trimmed"
        }
        val parsed = runCatching { Uri.parse(withScheme) }.getOrNull() ?: return ""
        if (parsed.host.isNullOrBlank()) return ""
        return withScheme
    }

    private fun openExternal(uri: Uri): Boolean {
        return runCatching {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
            true
        }.getOrDefault(false)
    }

    override fun onDestroy() {
        cancelAutoRetry()
        cancelLoadTimers()
        webView.destroy()
        super.onDestroy()
    }

    companion object {
        private const val PREFS_NAME = "marketpulse_prefs"
        private const val KEY_SERVER_URL = "server_url"
    }
}
