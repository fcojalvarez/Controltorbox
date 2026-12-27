package com.controltorbox.app

import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.animateColor
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.LocalIndication
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxScope
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.composed
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

/*
 * Piezas con movimiento que comparten las pantallas. Compose ya respeta el ajuste
 * «Quitar animaciones» de Android, así que aquí no hace falta tratarlo aparte.
 */

/** false en las capturas de los tests, que solo ven el primer fotograma. */
val LocalMotion = staticCompositionLocalOf { true }

/** Fracción que crece desde 0 al aparecer y se mueve con suavidad al cambiar. */
@Composable
fun animatedFraction(target: Float): State<Float> {
    val motion = LocalMotion.current
    var started by rememberSaveable { mutableStateOf(!motion) }
    LaunchedEffect(Unit) { started = true }
    return animateFloatAsState(
        if (started) target.coerceIn(0f, 1f) else 0f, tween(700, easing = FastOutSlowInEasing), label = "barra",
    )
}

/** Toque con respuesta: se encoge un poco al pulsar. */
fun Modifier.tappable(shape: Shape, onClick: () -> Unit): Modifier = composed {
    val source = remember { MutableInteractionSource() }
    val pressed by source.collectIsPressedAsState()
    val scale by animateFloatAsState(if (pressed) 0.97f else 1f, label = "pulsado")
    graphicsLayer { scaleX = scale; scaleY = scale }
        .clip(shape)
        .clickable(interactionSource = source, indication = LocalIndication.current, role = Role.Button, onClick = onClick)
}

/** Número que rueda hacia arriba o hacia abajo al cambiar. */
@Composable
fun AnimatedCount(value: Int, modifier: Modifier = Modifier) {
    AnimatedContent(
        value, modifier = modifier, label = "numero",
        transitionSpec = {
            val dir = if (targetState > initialState) 1 else -1
            (slideInVertically { it * dir / 2 } + fadeIn()) togetherWith (slideOutVertically { -it * dir / 2 } + fadeOut())
        },
    ) { Text("$it", fontSize = 28.sp, fontWeight = FontWeight.Bold, color = C.c.text) }
}

/** Cabecera de pestaña con el botón de recargar, que gira mientras carga. */
@Composable
fun TabHeader(title: String, loading: Boolean, onRefresh: () -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text(title, fontSize = 28.sp, fontWeight = FontWeight.Bold, color = C.c.text, modifier = Modifier.weight(1f).padding(vertical = 6.dp))
        IconButton(onClick = onRefresh, enabled = !loading, modifier = Modifier.clip(CircleShape).background(C.c.surface)) {
            val spin = if (loading && LocalMotion.current) {
                rememberInfiniteTransition(label = "recargar")
                    .animateFloat(0f, 360f, infiniteRepeatable(tween(900, easing = LinearEasing)), label = "giro")
            } else null
            Icon(
                Ic.Refresh, if (loading) "Cargando" else "Recargar", tint = C.c.text,
                modifier = Modifier.size(20.dp).graphicsLayer { rotationZ = spin?.value ?: 0f },
            )
        }
    }
}

/** Contenido de una pestaña que se recarga tirando hacia abajo. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun RefreshBox(vm: MainViewModel, state: UiState, content: @Composable BoxScope.() -> Unit) {
    // El círculo solo sale si has tirado tú; el resto de recargas giran el botón.
    var pulled by remember { mutableStateOf(false) }
    LaunchedEffect(state.loading) { if (!state.loading) pulled = false }
    PullToRefreshBox(
        isRefreshing = pulled && state.loading, onRefresh = { pulled = true; vm.refresh() },
        modifier = Modifier.fillMaxSize().statusBarsPadding(), content = content,
    )
}

/** Pantalla o lista sin nada que mostrar. */
@Composable
fun EmptyState(icon: ImageVector, title: String, text: String, good: Boolean = false) {
    val c = C.c
    Column(
        Modifier.fillMaxWidth().padding(horizontal = 24.dp, vertical = 48.dp),
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        IconTile(icon, if (good) c.green else c.chipText, if (good) c.greenSoft else c.chip, size = 56.dp)
        Text(title, fontSize = 17.sp, fontWeight = FontWeight.Bold, color = c.text, modifier = Modifier.padding(top = 8.dp))
        Text(text, fontSize = 14.sp, color = c.muted, textAlign = TextAlign.Center)
    }
}

/** Silueta de la pantalla mientras llega la primera lista de TorBox. */
@Composable
fun LoadingSkeleton(title: String) {
    val c = C.c
    val color = if (LocalMotion.current) {
        rememberInfiniteTransition(label = "carga")
            .animateColor(c.chip, c.border, infiniteRepeatable(tween(800), RepeatMode.Reverse), label = "pulso")
    } else null
    val block = @Composable { m: Modifier, r: Int ->
        Box(m.clip(RoundedCornerShape(r.dp)).background(color?.value ?: c.chip))
    }
    Column(
        Modifier.fillMaxSize().statusBarsPadding().padding(horizontal = 16.dp).padding(top = 12.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(title, fontSize = 28.sp, fontWeight = FontWeight.Bold, color = c.text, modifier = Modifier.padding(vertical = 6.dp))
        block(Modifier.fillMaxWidth().height(190.dp), 24)
        repeat(2) {
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                block(Modifier.weight(1f).height(150.dp), 20)
                block(Modifier.weight(1f).height(150.dp), 20)
            }
        }
    }
}
