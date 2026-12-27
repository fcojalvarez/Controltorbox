package com.controltorbox.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

@Composable
fun HomeScreen(vm: MainViewModel, state: UiState, nav: Nav) {
    val c = C.c
    val review = state.reviewRows
    val sure = state.noEsCount
    val unknown = state.unknownRows.size
    val groups = state.duplicateGroups
    val expiring = state.expiringRows
    RefreshBox(vm, state) {
        Column(
            Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp).padding(top = 12.dp, bottom = 24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            TabHeader("Tu TorBox", state.loading, vm::refresh)
            StorageCard(state)

            // Un único siguiente paso: lo más seguro de borrar primero.
            when {
                sure > 0 -> "Revisar lo que no tiene español" to Route.Review
                groups.isNotEmpty() -> "Revisar duplicados" to Route.Dups
                review.isNotEmpty() -> "Revisar los que faltan" to Route.Review
                else -> null
            }?.let { (label, route) -> PillButton(label, { nav.open(route) }, height = 52.dp, modifier = Modifier.fillMaxWidth()) }

            TileRow {
                Tile(
                    label = "Por revisar", value = review.size, icon = Ic.NoAudio, tint = c.orange, tileBg = c.orangeSoft,
                    sub = when {
                        review.isEmpty() -> "Todo revisado"
                        sure > 0 -> "$sure sin español · ${Format.size(review.filter { it.status == AudioStatus.NO_ES }.sumOf { it.size })}"
                        else -> "Idioma por confirmar"
                    },
                    onClick = if (review.isEmpty()) null else ({ nav.open(Route.Review) }),
                )
                Tile(
                    label = "Duplicados", value = groups.size, icon = Ic.Copy, tint = c.accent, tileBg = c.accentSoft,
                    sub = if (groups.isEmpty()) "Nada repetido" else "Libera ${Format.size(state.duplicateFreeable)}",
                    onClick = if (groups.isEmpty()) null else ({ nav.open(Route.Dups) }),
                )
            }
            TileRow {
                Tile(
                    label = "Sin comprobar", value = unknown, icon = Ic.Wave, tint = c.chipText, tileBg = c.chip, chevron = false,
                    sub = state.analyzing ?: if (unknown == 0) "Todo comprobado" else "El nombre no lo dice",
                    action = if (unknown > 0 && state.analyzing == null) "Analizar audio" else null,
                    progress = state.analyzeProgress.takeIf { state.analyzing != null },
                    onClick = if (unknown == 0 || state.analyzing != null) null else vm::analyzeUnknown,
                )
                Tile(
                    label = "Caduca pronto", value = expiring.size, icon = Ic.Clock, tint = c.orange, tileBg = c.orangeSoft,
                    sub = expiring.firstOrNull()?.item?.expiresAtInstant?.let { Expiry.label(it).replaceFirstChar { ch -> ch.uppercase() } } ?: "Nada cerca de caducar",
                    onClick = if (expiring.isEmpty()) null else ({ vm.setFilter(LibraryFilter.EXPIRING); nav.goTab(Tab.LIBRARY) }),
                )
            }

            val recent = state.recent
            if (recent.isNotEmpty()) {
                Column(Modifier.padding(top = 8.dp)) {
                    SectionTitle("Añadido hace poco")
                    AppCard(radius = 18.dp) {
                        Column {
                            recent.forEachIndexed { i, r ->
                                Box(Modifier.fillMaxWidth().clickable { nav.open(Route.Detail(r.key)) }.padding(horizontal = 16.dp)) {
                                    ItemLine(
                                        r, trailingDup = false,
                                        metaOverride = listOfNotNull(Dates.relative(r.createdAt), Format.size(r.size)).joinToString(" · "),
                                    )
                                }
                                if (i < recent.lastIndex) HorizontalDivider(color = c.chip, modifier = Modifier.padding(horizontal = 16.dp))
                            }
                        }
                    }
                }
            }
        }
    }
}

/** Espacio ocupado: cuánto hay, hasta dónde llega y cuánto se puede liberar. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun StorageCard(state: UiState) {
    val c = C.c
    val used = state.totalSize
    val free = minOf(used, state.reclaimable)
    val account = state.accountLimit
    val alert = state.alertLimit
    // La barra llega hasta el límite de la cuenta; si no se conoce, hasta tu aviso.
    val scale = maxOf(account ?: alert ?: used, used, 1L).toFloat()
    val over = alert != null && used > alert
    val small = @Composable { text: String, color: Color -> Text(text, fontSize = 13.sp, color = color) }

    Surface(color = c.hero, shape = RoundedCornerShape(24.dp), modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(20.dp)) {
            Row {
                Box(Modifier.weight(1f)) { small("Espacio ocupado", Hero.muted) }
                state.planName?.let { small("Plan $it", Hero.muted) }
            }
            val (num, unit) = Format.size(used).split(" ").let { it[0] to it.getOrElse(1) { "" } }
            Row(Modifier.padding(top = 2.dp)) {
                Text(num, fontSize = 48.sp, fontWeight = FontWeight.Bold, color = Hero.text, modifier = Modifier.alignByBaseline())
                Text(" $unit" + (account?.let { " de ${Format.size(it)}" } ?: ""), fontSize = 16.sp, color = Hero.muted, modifier = Modifier.alignByBaseline())
            }

            val fill = animatedFraction(used / scale)
            val freeShare = animatedFraction(if (used > 0) free.toFloat() / used else 0f)
            Canvas(Modifier.padding(top = 10.dp).fillMaxWidth().height(16.dp).clip(RoundedCornerShape(8.dp))) {
                val w = size.width * fill.value
                drawRect(c.heroTrack)
                drawRect(Hero.fill, size = Size(w, size.height))
                val f = w * freeShare.value
                drawRect(Hero.free, topLeft = Offset(w - f, 0f), size = Size(f, size.height))
                if (alert != null && alert < scale) {
                    drawRect(Hero.text, topLeft = Offset(size.width * (alert / scale) - 1.5.dp.toPx(), 0f), size = Size(3.dp.toPx(), size.height))
                }
            }

            FlowRow(Modifier.padding(top = 10.dp), horizontalArrangement = Arrangement.spacedBy(16.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                if (alert != null) Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(Modifier.padding(end = 7.dp).size(width = 3.dp, height = 11.dp).background(Hero.text))
                    small(if (over) "Has pasado tu límite de ${Format.size(alert)}" else "Tu límite: ${Format.size(alert)}", if (over) Hero.free else Hero.muted)
                }
                Kind.entries.forEach { k -> state.sizeOf(k).takeIf { it > 0 }?.let { small("${k.label} ${Format.size(it)}", Hero.muted) } }
            }

            if (free > 0) {
                HorizontalDivider(color = c.heroTrack, modifier = Modifier.padding(vertical = 14.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(Modifier.size(12.dp).background(Hero.free, RoundedCornerShape(4.dp)))
                    Text("  Puedes liberar ", fontSize = 15.sp, color = Hero.text)
                    Text(Format.size(free), fontSize = 15.sp, fontWeight = FontWeight.Bold, color = Hero.text)
                }
            }
        }
    }
}

/** Dos fichas a la misma altura. */
@Composable
private fun TileRow(content: @Composable RowScope.() -> Unit) =
    Row(Modifier.fillMaxWidth().height(IntrinsicSize.Max), horizontalArrangement = Arrangement.spacedBy(12.dp), content = content)

@Composable
private fun RowScope.Tile(
    label: String, value: Int, icon: ImageVector, tint: Color, tileBg: Color, sub: String,
    onClick: (() -> Unit)?, chevron: Boolean = true, action: String? = null, progress: Float? = null,
) {
    val c = C.c
    val shape = RoundedCornerShape(20.dp)
    val done = value == 0 && progress == null
    AppCard(
        radius = 20.dp,
        modifier = Modifier.weight(1f).fillMaxHeight().then(if (onClick != null) Modifier.tappable(shape, onClick) else Modifier),
    ) {
        Column(Modifier.padding(14.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                if (done) IconTile(Ic.Check, c.green, c.greenSoft) else IconTile(icon, tint, tileBg)
                Spacer(Modifier.weight(1f))
                if (onClick != null && chevron) Icon(Ic.Chevron, null, tint = c.faint, modifier = Modifier.size(20.dp))
            }
            AnimatedCount(value, Modifier.padding(top = 6.dp))
            Text(label, fontSize = 15.sp, fontWeight = FontWeight.SemiBold, color = c.text)
            Text(sub, fontSize = 13.sp, lineHeight = 18.sp, color = c.muted)
            if (progress != null) {
                val p = animatedFraction(progress)
                LinearProgressIndicator(
                    progress = { p.value }, modifier = Modifier.padding(top = 8.dp).fillMaxWidth().height(4.dp),
                    color = c.accent, trackColor = c.chip, gapSize = 0.dp, drawStopIndicator = {},
                )
            }
            if (action != null) Text(action, fontSize = 13.sp, fontWeight = FontWeight.SemiBold, color = c.accent, modifier = Modifier.padding(top = 4.dp))
        }
    }
}
