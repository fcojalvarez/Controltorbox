package com.controltorbox.app

import android.Manifest
import android.content.Intent
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.lifecycle.compose.collectAsStateWithLifecycle

class MainActivity : ComponentActivity() {
    private val vm: MainViewModel by viewModels()
    private val nav get() = vm.nav

    private val notificationPermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        Notifications.createChannel(this)
        MonitorWorker.schedule(this)
        if (vm.store.token.isNotBlank()) askNotificationPermission()
        // Al girar el móvil se recrea la actividad con el mismo aviso: no hay que volver a abrirlo.
        if (savedInstanceState == null) handleIntent(intent)
        setContent {
            AppTheme {
                val state by vm.state.collectAsStateWithLifecycle()
                LaunchedEffect(Unit) { vm.refreshIfStale() }
                AppRoot(vm, state, nav, onTokenSaved = ::askNotificationPermission)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIntent(intent)
        vm.refreshIfStale()
    }

    /** Al tocar una notificación se abre directamente la pantalla que corresponde. */
    private fun handleIntent(intent: Intent?) {
        when (intent?.getStringExtra(EXTRA_FILTER)) {
            FILTER_NO_ES -> { nav.goTab(Tab.HOME); nav.open(Route.Review) }
            FILTER_DUPS -> { nav.goTab(Tab.HOME); nav.open(Route.Dups) }
            SHOW_UPDATE -> { nav.goTab(Tab.HOME); vm.reloadUpdate() }
            FILTER_EXPIRING -> { nav.goTab(Tab.LIBRARY); vm.setFilter(LibraryFilter.EXPIRING) }
        }
    }

    private fun askNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33 && !Notifications.canNotify(this)) {
            notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    companion object {
        const val EXTRA_FILTER = "filter"
        const val FILTER_NO_ES = "no_es"
        const val FILTER_DUPS = "dups"
        const val SHOW_UPDATE = "update"
        const val FILTER_EXPIRING = "expiring"
    }
}
