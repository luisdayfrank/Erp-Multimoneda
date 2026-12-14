from django.db import models, transaction
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from decimal import Decimal
from django.db import transaction
from django.utils import timezone

# ==============================================================================
# 1. CONFIGURACIÓN Y CATÁLOGOS
# ==============================================================================

class ConfiguracionGlobal(models.Model):
    moneda_principal = models.CharField(max_length=10, default='USD', help_text="Ej. USD")
    moneda_secundaria = models.CharField(max_length=10, default='BS', help_text="Ej. BS")
    tasa_cambio_actual = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('1.00'))
    permitir_stock_negativo = models.BooleanField(default=False, help_text="Permite vender sin stock disponible")

    # >>> NUEVO CAMPO DE SEGURIDAD PARA EL POS <<<
    cajero_puede_cambiar_precio = models.BooleanField(
        default=False, 
        help_text="Permite a los usuarios con rol 'Cajero' modificar el precio de los productos en el POS"
    )

    tasa_actualizada_el = models.DateTimeField(
        null=True, blank=True,
        help_text="Fecha y hora de la última actualización de la tasa"
    )

    # >>> FASE 1.5 (Anexo A/C): Vuelto configurable <<<
    permitir_vuelto_a_saldo_favor = models.BooleanField(
        default=True,
        help_text="Permite guardar el excedente (vuelto) como saldo a favor del cliente"
    )
    permitir_vuelto_a_cxc = models.BooleanField(
        default=True,
        help_text="Permite aplicar el excedente (vuelto) a deudas pendientes del cliente"
    )
    vuelto_obligatorio_efectivo = models.BooleanField(
        default=False,
        help_text="Si está activo, el vuelto solo puede entregarse en efectivo "
                  "(el backend rechaza distribuciones a deuda o saldo a favor)"
    )

    # >>> FASE 1.6 (Anexo B/C): Historial de tasas + consulta BCV <<<
    registrar_historial_tasas = models.BooleanField(
        default=True,
        help_text="Si está activo, cada actualización de tasa crea/actualiza "
                  "una fila en TasaCambioDiaria"
    )
    usar_tasa_bcv = models.BooleanField(
        default=False,
        help_text="Si está activo, se consulta automáticamente la tasa oficial "
                  "del BCV al actualizar la tasa del día (requiere internet)"
    )
    bcv_timeout_segundos = models.PositiveSmallIntegerField(
        default=5,
        help_text="Timeout (segundos) para cada intento de consulta al API del BCV"
    )
    mostrar_diferencia_tasa_en_pos = models.BooleanField(
        default=True,
        help_text="El modal de tasa del POS muestra la tasa BCV y la diferencia %"
    )
    alertar_si_diferencia_tasa_supera = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'),
        help_text="Si la diferencia porcentual BCV vs negocio supera este valor, "
                  "el POS muestra una alerta. 0 = desactivado."
    )


    class Meta:
        verbose_name = "Configuración Global"
        verbose_name_plural = "Configuraciones Globales"

    def save(self, *args, **kwargs):
        if self.__class__.objects.count() > 0 and not self.pk:
            raise ValidationError("Solo puede existir una instancia de ConfiguracionGlobal")
        # FASE 1.6: combinación inválida del Anexo B -> usar BCV exige historial.
        if self.usar_tasa_bcv and not self.registrar_historial_tasas:
            self.registrar_historial_tasas = True
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Configuración Tasa: {self.tasa_cambio_actual} {self.moneda_secundaria}/{self.moneda_principal}"


class TasaCambioDiaria(models.Model):
    """
    FASE 1.6 (Anexo B) — Una fila por día. Inmutable una vez usado en cierre.
    Registra la tasa oficial BCV y la tasa que aplicó el negocio, para auditoría
    cambiaria, detección de spread y reconstrucción de cálculos históricos.
    """

    fecha = models.DateField(unique=True, db_index=True)

    # --- Tasa oficial BCV ---
    tasa_bcv = models.DecimalField(
        max_digits=15, decimal_places=4, null=True, blank=True,
        help_text="Tasa oficial publicada por el BCV (BS/USD)"
    )
    tasa_bcv_fuente = models.CharField(
        max_length=100, blank=True,
        help_text="Ej: 'dolarapi.com', 'pydolarve.org', 'manual'"
    )
    tasa_bcv_obtenida_el = models.DateTimeField(null=True, blank=True)
    tasa_bcv_es_manual = models.BooleanField(default=False)

    # --- Tasa aplicada por el negocio ---
    tasa_negocio = models.DecimalField(
        max_digits=15, decimal_places=4,
        help_text="Tasa que usa el negocio en POS y compras"
    )
    tasa_negocio_motivo = models.CharField(
        max_length=250, blank=True,
        help_text="Opcional: motivo de diferencia con BCV (comisión, spread, etc.)"
    )

    # --- Metadatos ---
    usuario_actualizo = models.ForeignKey(
        'Usuario', on_delete=models.RESTRICT, null=True, blank=True
    )
    creado_el = models.DateTimeField(auto_now_add=True)
    actualizado_el = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-fecha']
        verbose_name = "Tasa de Cambio Diaria"
        verbose_name_plural = "Tasas de Cambio Diarias"

    @property
    def diferencia_porcentual(self):
        if self.tasa_bcv and self.tasa_bcv > 0:
            return ((self.tasa_negocio - self.tasa_bcv) / self.tasa_bcv) * 100
        return None

    @property
    def diferencia_absoluta(self):
        if self.tasa_bcv:
            return self.tasa_negocio - self.tasa_bcv
        return None

    def __str__(self):
        return f"{self.fecha}: negocio {self.tasa_negocio} / BCV {self.tasa_bcv or '—'}"


class Impuesto(models.Model):
    nombre = models.CharField(max_length=50, unique=True, help_text="Ej. IVA, Exento")
    porcentaje = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'), help_text="Ej. 16.00")

    def clean(self):
        # FIX VENTAS-5: un impuesto tipeado como 1600 en vez de 16 multiplicaba
        # el total de cada venta por 17 y desinflaba el dashboard en cuestión de
        # horas. Aquí se corta de raíz en el admin.
        from django.core.exceptions import ValidationError
        if self.porcentaje is not None and (self.porcentaje < 0 or self.porcentaje > 100):
            raise ValidationError({'porcentaje': 'El porcentaje debe estar entre 0 y 100.'})

    def __str__(self):
        return f"{self.nombre} ({self.porcentaje}%)"

class UnidadMedida(models.Model):
    nombre = models.CharField(max_length=50, unique=True, help_text="Ej. Kilogramo, Unidad")
    sigla = models.CharField(max_length=10, unique=True, help_text="Ej. kg, und")

    def __str__(self):
        return f"{self.nombre} ({self.sigla})"

class Almacen(models.Model):
    nombre = models.CharField(max_length=100)
    direccion = models.TextField(blank=True, null=True)
    activo = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "Almacenes"

    def __str__(self):
        return self.nombre


# ==============================================================================
# 2. USUARIOS Y ENTIDADES
# ==============================================================================

class Usuario(AbstractUser):
    ROLES = (
        ('ADMIN', 'Administrador'),
        ('GERENTE', 'Gerente'),
        ('CAJERO', 'Cajero'),
    )
    rol = models.CharField(max_length=15, choices=ROLES, default='CAJERO')

    def __str__(self):
        return f"{self.username} - {self.get_rol_display()}"

class EntidadComercial(models.Model):
    """
    Clase base abstracta para evitar repetir código entre Cliente y Proveedor.
    """
    nombre = models.CharField(max_length=150)
    documento = models.CharField(max_length=50, unique=True, help_text="RIF, Cédula, NIT, etc.")
    telefono = models.CharField(max_length=20, blank=True, null=True)
    direccion = models.TextField(blank=True, null=True)
    limite_credito = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        abstract = True

class Cliente(EntidadComercial):
    # >>> NUEVO: Saldo a favor para abonos que exceden la deuda <<<
    saldo_a_favor = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Saldo positivo acumulado por abonos superiores a la deuda. Se aplica automáticamente en próximas compras a crédito."
    )
    # >>> NUEVO: Deuda inicial para migrar clientes antiguos sin crear venta <<<
    deuda_inicial = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Deuda previa del cliente antes de usar el sistema. Se convierte en CxC al guardar."
    )

    def save(self, *args, **kwargs):
        from .models import CuentaPorCobrar

        is_new = self.pk is None
        super().save(*args, **kwargs)

        # La CxC de deuda inicial se crea SOLO con el cliente nuevo.
        # Después nunca se borra ni se recrea: solo se ajusta por diferencia
        # (ver _sincronizar_deuda_inicial) para no perder fecha ni abonos.
        if is_new:
            if self.deuda_inicial > Decimal('0.00'):
                CuentaPorCobrar.objects.create(
                    cliente=self,
                    venta=None,
                    es_deuda_inicial=True,
                    monto_total=self.deuda_inicial,
                    saldo_pendiente=self.deuda_inicial,
                    estado='PENDIENTE',
                    fecha_creacion=timezone.localdate(),
                )
        else:
            self._sincronizar_deuda_inicial()

    def _sincronizar_deuda_inicial(self):
        """
        Mantiene la CxC de deuda inicial alineada con el campo `deuda_inicial`
        SIN tocar su fecha original ni borrar/recrear registros con pagos.
        Nunca toca los créditos de ruta (venta=None pero es_deuda_inicial=False).
        """
        from .models import CuentaPorCobrar

        cxc = CuentaPorCobrar.objects.filter(cliente=self, es_deuda_inicial=True).first()
        if cxc is None:
            # Compatibilidad con CxC antiguas creadas sin el flag: se marcan,
            # no se crean duplicados.
            legacy = CuentaPorCobrar.objects.filter(
                cliente=self, venta=None, origen_ruta__isnull=True
            ).first()
            if legacy:
                legacy.es_deuda_inicial = True
                legacy.save(update_fields=['es_deuda_inicial'])
                cxc = legacy

        # Si la deuda se puso en 0, eliminar la CxC inicial SOLO si no tiene pagos
        if self.deuda_inicial <= Decimal('0.00'):
            if cxc and not cxc.pagos.exists():
                cxc.delete()
            return

        if cxc is None:
            # Se restauró una deuda inicial que no tenía CxC: se crea con fecha de hoy
            CuentaPorCobrar.objects.create(
                cliente=self,
                venta=None,
                es_deuda_inicial=True,
                monto_total=self.deuda_inicial,
                saldo_pendiente=self.deuda_inicial,
                estado='PENDIENTE',
                fecha_creacion=timezone.localdate(),
            )
            return

        # Corrección del monto: se ajusta por diferencia preservando fecha y abonos
        delta = self.deuda_inicial - cxc.monto_total
        if delta != Decimal('0.00'):
            cxc.monto_total = self.deuda_inicial
            cxc.saldo_pendiente = max(Decimal('0.00'), cxc.saldo_pendiente + delta)
            if cxc.saldo_pendiente <= Decimal('0.00'):
                cxc.estado = 'PAGADA'
            elif cxc.estado == 'PAGADA':
                cxc.estado = 'PENDIENTE'
            cxc.save()
    def __str__(self):
        return f"Cliente: {self.nombre}"

class Proveedor(EntidadComercial):
    def __str__(self):
        return f"Proveedor: {self.nombre}"


# ==============================================================================
# 3. INVENTARIO AVANZADO Y PRESENTACIONES
# ==============================================================================

class Categoria(models.Model):
    nombre = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return self.nombre

class Producto(models.Model):
    """
    Catálogo central de productos. Aquí NO se guarda el stock ni el precio de venta final,
    solo el costo de la unidad mínima (base).
    """
    codigo_base = models.CharField(max_length=50, unique=True)
    nombre = models.CharField(max_length=200)
    categoria = models.ForeignKey(Categoria, on_delete=models.RESTRICT)
    unidad_medida = models.ForeignKey(UnidadMedida, on_delete=models.RESTRICT, help_text="Unidad mínima de control")
    impuesto = models.ForeignKey(Impuesto, on_delete=models.RESTRICT)
    costo_base_moneda_principal = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    fecha_creacion = models.DateTimeField(auto_now_add=True)

    # >>> NUEVO: Stock inicial al crear el producto <<<
    stock_inicial = models.DecimalField(
        max_digits=15, decimal_places=4, default=Decimal('0.0000'),
        help_text="Stock con el que inicia este producto en el sistema."
    )
    # >>> NUEVO: Almacén donde se deposita el stock inicial <<<
    almacen_inicial = models.ForeignKey(
        Almacen, on_delete=models.RESTRICT, null=True, blank=True,
        help_text="Almacén donde se depositará el stock inicial. Si no se selecciona, se usará el primer almacén activo."
    )

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)

        # Si es nuevo producto y tiene stock_inicial > 0, crear inventario
        if is_new and self.stock_inicial > Decimal('0.00'):
            almacen = self.almacen_inicial or Almacen.objects.filter(activo=True).first()
            if almacen:
                InventarioAlmacen.objects.create(
                    producto=self,
                    almacen=almacen,
                    stock_actual_unidades_base=self.stock_inicial
                )

    def __str__(self):
        return f"{self.codigo_base} - {self.nombre}"

class PresentacionProducto(models.Model):
    """
    Variantes de empaque o presentaciones para la compra/venta (ej. Unidad, Caja x 12, Bulto x 24).
    """
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name='presentaciones')
    unidad_medida = models.ForeignKey('UnidadMedida', on_delete=models.RESTRICT, null=True, help_text="Ej. Caja, Bulto, Unidad")
    factor_conversion = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('1.0000'))
    precio_venta_principal = models.DecimalField(max_digits=15, decimal_places=4)

    class Meta:
        verbose_name_plural = "Presentaciones de Productos"

    @property
    def costo_presentacion(self):
        """Calcula el costo dinámico de esta presentación en base al costo del producto."""
        if self.producto and self.producto.costo_base_moneda_principal:
            return self.producto.costo_base_moneda_principal * self.factor_conversion
        return Decimal('0.00')

    @property
    def margen_ganancia_porcentaje(self):
        # 1. PROTECCIÓN: Si es una fila vacía del Admin, devolvemos 0
        if self.precio_venta_principal is None or self.factor_conversion is None:
            return Decimal('0.00')

        # Opcional: También asegurarnos de que el producto exista (por si acaso)
        if not self.producto_id or self.producto.costo_base_moneda_principal is None:
            return Decimal('0.00')

        # 2. Tu código original se mantiene igual a partir de aquí
        costo = self.producto.costo_base_moneda_principal * self.factor_conversion
        ganancia_neta = self.precio_venta_principal - costo

        # Validación extra para evitar división por cero
        if costo == Decimal('0.00'):
            return Decimal('100.00')

        return (ganancia_neta / costo) * Decimal('100.00')

    def __str__(self):
        return f"{self.producto.nombre} - {self.unidad_medida.sigla} (x{self.factor_conversion})"

class InventarioAlmacen(models.Model):
    producto = models.ForeignKey(Producto, on_delete=models.CASCADE, related_name='stock_por_almacen')
    almacen = models.ForeignKey(Almacen, on_delete=models.CASCADE)
    stock_actual_unidades_base = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))

    class Meta:
        unique_together = ('producto', 'almacen')
        verbose_name_plural = "Inventarios en Almacenes"

    def __str__(self):
        return f"{self.producto.nombre} en {self.almacen.nombre}: {self.stock_actual_unidades_base} {self.producto.unidad_medida.sigla}"
# ==============================================================================
# 3.5. CONTROL DE CAJA Y TURNOS
# ==============================================================================

class SesionCaja(models.Model):
    ESTADOS_SESION = (
        ('ABIERTA', 'Abierta'),
        ('CERRADA', 'Cerrada'),
    )

    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT, help_text="Cajero responsable")
    fecha_apertura = models.DateTimeField(auto_now_add=True)
    fecha_cierre = models.DateTimeField(blank=True, null=True)
    estado = models.CharField(max_length=15, choices=ESTADOS_SESION, default='ABIERTA')

    # Fondos con los que el cajero inicia el turno (Sencillo/Cambio)
    fondo_inicial_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    fondo_inicial_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Lo que el cajero declara tener físicamente al cerrar el turno (Ciego)
    reporte_cierre_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    reporte_cierre_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # >>> FASE 1A: tasa vigente al ABRIR la sesión (foto del momento) <<<
    # Necesaria para el cuadre cambiario del cierre. Si queda vacía, se autorellena
    # al crear la sesión con ConfiguracionGlobal.tasa_cambio_actual.
    tasa_apertura = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
        help_text="Tasa de cambio vigente al abrir la sesión (se autollená al crearla)."
    )

    class Meta:
        verbose_name_plural = "Sesiones de Caja"

    def save(self, *args, **kwargs):
        # FASE 1A: capturar la tasa de apertura solo al crear la sesión.
        # Nunca se recalcula después (es una foto histórica).
        if not self.pk and self.tasa_apertura is None:
            config = ConfiguracionGlobal.objects.first()
            if config:
                self.tasa_apertura = config.tasa_cambio_actual
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Sesión #{self.id} - {self.usuario.username} ({self.estado})"

    @property
    def total_ventas_principal(self):
        """Calcula el total vendido en moneda principal durante esta sesión.

        FASE 1B: cálculo en BD con aggregate (evita el N+1 de sum() en Python).
        Semántica idéntica al comportamiento anterior.
        """
        return self.ventas.filter(estado='PROCESADA').aggregate(
            total=models.Sum('total_principal')
        )['total'] or Decimal('0.00')

    # ==============================================================================
    # UBICACIÓN CORRECTA: ESTAS PROPERTIES DEBEN IR AQUÍ ADENTRO
    # ==============================================================================
    @property
    def total_egresos_caja_principal(self):
        """Suma de todas las salidas de efectivo en esta sesión."""
        return self.egresos_efectivo.aggregate(
            total=models.Sum('monto_equivalente_principal')
        )['total'] or Decimal('0.00')

    @property
    def descuadre_principal(self):
        """
        Nueva fórmula: Físico - (Fondo + Ventas - Gastos)
        """
        esperado = (self.fondo_inicial_principal + self.total_ventas_principal) - self.total_egresos_caja_principal
        return self.reporte_cierre_principal - esperado

# ==============================================================================
# 4. TRANSACCIONES (VENTAS Y COMPRAS)
# ==============================================================================
class MetodoPago(models.Model):
    nombre = models.CharField(max_length=50, unique=True, help_text="Ej. Efectivo USD, Pago Móvil, Zelle")
    MONEDAS = (('PRINCIPAL', 'Moneda Principal (USD)'), ('SECUNDARIA', 'Moneda Secundaria (BS)'))
    moneda_referencia = models.CharField(max_length=15, choices=MONEDAS, default='PRINCIPAL')
    activo = models.BooleanField(default=True)
    # >>> FASE 1A: distingue efectivo físico (gaveta) de dinero electrónico (banco) <<<
    es_efectivo = models.BooleanField(
        default=False,
        help_text="True solo para Efectivo USD y Efectivo BS. "
                  "Los métodos electrónicos (Pago Móvil, Zelle, Punto, Transferencia) van al banco."
    )

    def __str__(self):
        return self.nombre

class TransaccionBase(models.Model):
    """
    Modelo abstracto para reutilizar la lógica de cabeceras de facturación.
    """
    TIPOS = (
        ('CONTADO', 'Contado'),
        ('CREDITO', 'Crédito'),
    )
    ESTADOS = (
        ('BORRADOR', 'Borrador'),
        ('PROCESADA', 'Procesada'),
        ('ANULADA', 'Anulada'),
    )
    # Permitimos editar la fecha en el admin; por defecto toma "ahora".
    fecha = models.DateTimeField(default=timezone.now)
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT)
    almacen = models.ForeignKey(Almacen, on_delete=models.RESTRICT, help_text="Almacén de origen o destino")
    tipo = models.CharField(max_length=10, choices=TIPOS, default='CONTADO')
    estado = models.CharField(max_length=15, choices=ESTADOS, default='BORRADOR')

    # Datos Críticos Financieros (Fotos del momento de la transacción)
    tasa_cambio_historica = models.DecimalField(max_digits=15, decimal_places=2)
    subtotal_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_impuestos_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        abstract = True

class Venta(TransaccionBase):
    cliente = models.ForeignKey(Cliente, on_delete=models.RESTRICT)

    # NUEVO CAMPO: Conecta la venta con el turno del cajero
    # Usamos related_name='ventas' para poder hacer self.ventas.filter() en el cálculo de arriba
    sesion_caja = models.ForeignKey(SesionCaja, on_delete=models.RESTRICT, related_name='ventas', null=True, blank=True)

    # ======================================================================
    # >>> FASE 1A (Anexo A): REGISTRO EXPLÍCITO DEL VUELTO <<<
    # Hoy el excedente (pagos - total) no queda registrado como movimiento del
    # turno. Estos campos guardan cuánto hubo y cómo se distribuyó.
    # ======================================================================
    vuelto_total_principal = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Excedente total (pagos - total_venta) en USD equivalente"
    )
    vuelto_entregado_principal = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Parte del vuelto entregada físicamente en USD (sale de la gaveta)"
    )
    vuelto_entregado_secundaria = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Parte del vuelto entregada físicamente en BS (sale de la gaveta)"
    )
    vuelto_aplicado_cxc_principal = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Parte del vuelto aplicada a deudas viejas (CxC). NO sale de la gaveta"
    )
    vuelto_a_saldo_favor_principal = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Parte del vuelto guardada como saldo a favor del cliente. NO sale de la gaveta"
    )

    def __str__(self):
        return f"Venta #{self.id} - {self.cliente.nombre} - {self.total_principal}"

    @property
    def vuelto_asignado_principal(self):
        """Suma en USD equivalente de todas las asignaciones del vuelto."""
        tasa = self.tasa_cambio_historica or Decimal('1')
        return (
            self.vuelto_entregado_principal
            + (self.vuelto_entregado_secundaria / tasa if tasa > 0 else Decimal('0'))
            + self.vuelto_aplicado_cxc_principal
            + self.vuelto_a_saldo_favor_principal
        )

    # REEMPLAZAR el método procesar_venta completo dentro de class Venta
    def procesar_venta(self):
        """
        Procesa la venta con validaciones previas y manejo de errores robusto.
        """
        from django.db.models import Sum
        from decimal import Decimal
        
        resultado = {
            'saldo_favor_usado': Decimal('0.00'),
            'sobrante_abono': Decimal('0.00'),
            'saldo_restante': Decimal('0.00'),
            'estado_cxc': None,
        }

        # ========== VALIDACIONES PREVIAS ==========
        
        if self.estado != 'BORRADOR':
            raise ValueError("Solo se pueden procesar ventas en estado BORRADOR.")

        if not self.detalles.exists():
            raise ValueError("La venta no tiene productos. Agrega al menos un detalle.")

        config = ConfiguracionGlobal.objects.first()
        permitir_negativo = config.permitir_stock_negativo if config else False

        if not permitir_negativo:
            for detalle in self.detalles.all():
                cantidad_base = detalle.cantidad_presentacion * detalle.presentacion.factor_conversion
                inventario = InventarioAlmacen.objects.filter(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen
                ).first()
                
                if not inventario or inventario.stock_actual_unidades_base < cantidad_base:
                    disponible = inventario.stock_actual_unidades_base if inventario else Decimal('0')
                    raise ValueError(
                        f"Stock insuficiente para '{detalle.presentacion.producto.nombre}'. "
                        f"Disponible: {disponible}, Requerido: {cantidad_base}"
                    )

        if self.tipo == 'CONTADO':
            total_pagado = sum(
                pago.monto_equivalente_principal 
                for pago in self.pagos.all()
            )
            if total_pagado < self.total_principal:
                raise ValueError(
                    f"Venta de contado incompleta. Total: ${self.total_principal:.2f}, "
                    f"Pagado: ${total_pagado:.2f}"
                )

        if self.tipo == 'CREDITO':
            cliente = self.cliente
            if cliente.limite_credito == Decimal('-1.00'):
                raise ValueError(f"El cliente '{cliente.nombre}' tiene crédito restringido.")
            
            if cliente.limite_credito > 0:
                deuda_actual = CuentaPorCobrar.objects.filter(
                    cliente=cliente,
                    estado__in=['PENDIENTE', 'VENCIDA']
                ).exclude(venta=self).aggregate(
                    total=Sum('saldo_pendiente')
                )['total'] or Decimal('0.00')
                
                abono_inicial = sum(
                    pago.monto_equivalente_principal 
                    for pago in self.pagos.all()
                )
                nueva_deuda = max(Decimal('0.00'), self.total_principal - abono_inicial)
                
                if (deuda_actual + nueva_deuda) > cliente.limite_credito:
                    disponible = cliente.limite_credito - deuda_actual
                    raise ValueError(
                        f"Límite de crédito excedido. Deuda actual: ${deuda_actual:.2f}, "
                        f"Límite: ${cliente.limite_credito:.2f}. Disponible: ${disponible:.2f}"
                    )

        # ========== PROCESAMIENTO ==========
        
        with transaction.atomic():
            # 1. Descontar inventario
            for detalle in self.detalles.all():
                cantidad_descontar_base = detalle.cantidad_presentacion * detalle.presentacion.factor_conversion
                inventario, created = InventarioAlmacen.objects.get_or_create(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen,
                    defaults={'stock_actual_unidades_base': Decimal('0.00')}
                )
                inventario.stock_actual_unidades_base -= cantidad_descontar_base
                inventario.save()

            # >>> FASE 1.5 (Anexo A): distribución del vuelto <<<
            # Solo aplica si el payload envió 'vuelto_distribucion' Y hay
            # excedente real (pagos > total). Sin eso, comportamiento legacy.
            distribucion_vuelto = getattr(self, '_vuelto_distribucion', None)
            total_pagado_proc = sum(p.monto_equivalente_principal for p in self.pagos.all())
            vuelto_total_proc = max(Decimal('0.00'), total_pagado_proc - self.total_principal)
            usar_distribucion_vuelto = bool(distribucion_vuelto) and vuelto_total_proc > Decimal('0.00')

            if usar_distribucion_vuelto:
                resultado.update(
                    self._procesar_distribucion_vuelto(distribucion_vuelto, vuelto_total_proc)
                )

            # 2. Procesar pagos y CxC si es crédito
            if self.tipo == 'CREDITO' and not usar_distribucion_vuelto:
                cliente = self.cliente
                dinero_fisico = sum(pago.monto_equivalente_principal for pago in self.pagos.all())
                
                # PASO 1: Pagar CxC viejas con dinero físico (FIFO)
                facturas_pendientes = CuentaPorCobrar.objects.filter(
                    cliente=cliente,
                    estado__in=['PENDIENTE', 'VENCIDA']
                ).exclude(venta=self).order_by('fecha_creacion', 'id')

                abono_restante = dinero_fisico
                abonos_viejas = []

                for cxc_vieja in facturas_pendientes:
                    if abono_restante <= Decimal('0.00'):
                        break
                    monto_aplicar = min(abono_restante, cxc_vieja.saldo_pendiente)
                    if monto_aplicar > 0:
                        # FASE 1B: sesion_caja + origen='COBRO_POS' (este dinero ya
                        # está contado como PagoVenta → el cierre lo excluye para no
                        # doble contarlo) y método si el pago fue con un solo método.
                        metodo_unico = None
                        if self.pagos.count() == 1:
                            metodo_unico = self.pagos.first().metodo
                        PagoCuentaCobrar.objects.create(
                            cuenta=cxc_vieja,
                            usuario=self.usuario,
                            monto_abono_principal=monto_aplicar,
                            tasa_cambio_pago=self.tasa_cambio_historica,
                            metodo=metodo_unico,
                            sesion_caja=self.sesion_caja,
                            origen='COBRO_POS',
                            referencia=f"Abono desde POS - Venta #{self.id}"
                        )
                        cxc_vieja.saldo_pendiente -= monto_aplicar
                        if cxc_vieja.saldo_pendiente <= Decimal('0.00'):
                            cxc_vieja.saldo_pendiente = Decimal('0.00')
                            cxc_vieja.estado = 'PAGADA'
                        cxc_vieja.save()
                        abono_restante -= monto_aplicar
                        abonos_viejas.append({
                            'cxc_id': cxc_vieja.id,
                            'venta_id': cxc_vieja.venta.id if cxc_vieja.venta else None,
                            'monto_aplicado': monto_aplicar,
                            'saldo_restante': cxc_vieja.saldo_pendiente,
                            'estado': cxc_vieja.estado,
                            'origen': 'EFECTIVO'
                        })

                # PASO 1.5: Pagar CxC viejas con saldo a favor
                saldo_favor_usado = Decimal('0.00')
                if cliente.saldo_a_favor > Decimal('0.00'):
                    viejas_con_saldo = CuentaPorCobrar.objects.filter(
                        cliente=cliente,
                        estado__in=['PENDIENTE', 'VENCIDA']
                    ).exclude(venta=self).order_by('fecha_creacion', 'id')

                    for cxc_vieja in viejas_con_saldo:
                        if cliente.saldo_a_favor <= Decimal('0.00'):
                            break
                        if cxc_vieja.saldo_pendiente <= Decimal('0.00'):
                            continue
                        
                        monto_aplicar = min(cliente.saldo_a_favor, cxc_vieja.saldo_pendiente)
                        # FASE 1B: origen='SALDO_FAVOR' (no hubo dinero entrante)
                        PagoCuentaCobrar.objects.create(
                            cuenta=cxc_vieja,
                            usuario=self.usuario,
                            monto_abono_principal=monto_aplicar,
                            tasa_cambio_pago=self.tasa_cambio_historica,
                            sesion_caja=self.sesion_caja,
                            origen='SALDO_FAVOR',
                            referencia=f"Abono desde saldo a favor - Venta #{self.id}"
                        )
                        cxc_vieja.saldo_pendiente -= monto_aplicar
                        if cxc_vieja.saldo_pendiente <= Decimal('0.00'):
                            cxc_vieja.saldo_pendiente = Decimal('0.00')
                            cxc_vieja.estado = 'PAGADA'
                        cxc_vieja.save()
                        cliente.saldo_a_favor -= monto_aplicar
                        saldo_favor_usado += monto_aplicar
                        abonos_viejas.append({
                            'cxc_id': cxc_vieja.id,
                            'venta_id': cxc_vieja.venta.id if cxc_vieja.venta else None,
                            'monto_aplicado': monto_aplicar,
                            'saldo_restante': cxc_vieja.saldo_pendiente,
                            'estado': cxc_vieja.estado,
                            'origen': 'SALDO_A_FAVOR'
                        })
                    cliente.save(update_fields=['saldo_a_favor'])

                # PASO 1.6: Aplicar saldo a favor a nueva factura
                saldo_favor_a_nueva = Decimal('0.00')
                if cliente.saldo_a_favor > Decimal('0.00'):
                    viejas_restantes = CuentaPorCobrar.objects.filter(
                        cliente=cliente,
                        estado__in=['PENDIENTE', 'VENCIDA']
                    ).exclude(venta=self).count()
                    
                    if viejas_restantes == 0:
                        saldo_favor_a_nueva = min(cliente.saldo_a_favor, self.total_principal)
                        cliente.saldo_a_favor -= saldo_favor_a_nueva
                        cliente.save(update_fields=['saldo_a_favor'])

                resultado['abonos_cxc_viejas'] = abonos_viejas
                resultado['saldo_favor_usado'] = saldo_favor_usado + saldo_favor_a_nueva
                resultado['saldo_favor_a_nueva'] = saldo_favor_a_nueva

                # PASO 2: Calcular abono a nueva CxC
                abono_nueva_cxc = abono_restante + saldo_favor_a_nueva

                # PASO 3: Calcular saldo restante
                saldo_restante = self.total_principal - abono_nueva_cxc
                sobrante = Decimal('0.00')

                if saldo_restante < Decimal('0.00'):
                    sobrante = abs(saldo_restante)
                    cliente.saldo_a_favor += sobrante
                    cliente.save(update_fields=['saldo_a_favor'])
                    saldo_restante = Decimal('0.00')
                    estado_cxc = 'PAGADA'
                else:
                    estado_cxc = 'PAGADA' if saldo_restante <= Decimal('0.00') else 'PENDIENTE'

                resultado['sobrante_abono'] = sobrante
                resultado['saldo_restante'] = saldo_restante
                resultado['estado_cxc'] = estado_cxc
                resultado['abono_nueva_cxc'] = min(abono_nueva_cxc, self.total_principal)

                # >>> FASE 1B: registrar el excedente/vuelto de la venta a CRÉDITO <<<
                # Dinero de ESTA venta aplicado a deudas viejas (no salió de gaveta)
                # y sobrante guardado como saldo a favor. El vuelto entregado en
                # efectivo es 0: en crédito no se da cambio.
                vuelto_total_credito = max(Decimal('0.00'), dinero_fisico - self.total_principal)
                paso1_efectivo = sum(
                    ab['monto_aplicado'] for ab in abonos_viejas if ab.get('origen') == 'EFECTIVO'
                )
                self.vuelto_total_principal = vuelto_total_credito
                self.vuelto_aplicado_cxc_principal = min(paso1_efectivo, vuelto_total_credito)
                self.vuelto_a_saldo_favor_principal = sobrante
                self.vuelto_entregado_principal = Decimal('0.00')
                self.vuelto_entregado_secundaria = Decimal('0.00')

                # PASO 4: Calcular deuda total
                deuda_viejas_pendientes = CuentaPorCobrar.objects.filter(
                    cliente=cliente,
                    estado__in=['PENDIENTE', 'VENCIDA']
                ).exclude(venta=self).aggregate(total=Sum('saldo_pendiente'))['total'] or Decimal('0.00')
                deuda_total_cliente = deuda_viejas_pendientes + saldo_restante
                resultado['deuda_total_cliente'] = deuda_total_cliente

                # PASO 5: Crear CxC (la fecha del registro es la fecha real de la venta)
                cxc = CuentaPorCobrar.objects.create(
                    venta=self,
                    cliente=cliente,
                    monto_total=self.total_principal,
                    saldo_pendiente=saldo_restante,
                    estado=estado_cxc,
                    fecha_creacion=timezone.localtime(self.fecha).date()
                )

                # PASO 6: Registrar abono inicial
                monto_abono_registrado = min(abono_nueva_cxc, self.total_principal)
                if monto_abono_registrado > 0 or saldo_favor_a_nueva > 0 or sobrante > 0:
                    ref_parts = []
                    if monto_abono_registrado > 0:
                        ref_parts.append(f"Abono inicial: ${monto_abono_registrado:.2f}")
                    if saldo_favor_a_nueva > 0:
                        ref_parts.append(f"Saldo a favor usado: ${saldo_favor_a_nueva:.2f}")
                    if sobrante > 0:
                        ref_parts.append(f"Sobrante a favor: ${sobrante:.2f}")

                    metodo_unico = None
                    if self.pagos.count() == 1:
                        metodo_unico = self.pagos.first().metodo
                    PagoCuentaCobrar.objects.create(
                        cuenta=cxc,
                        usuario=self.usuario,
                        monto_abono_principal=monto_abono_registrado,
                        tasa_cambio_pago=self.tasa_cambio_historica,
                        metodo=metodo_unico,
                        sesion_caja=self.sesion_caja,
                        origen='COBRO_POS',
                        referencia=" | ".join(ref_parts)
                    )

                # PASO 7: Crear recibo
                abonos_para_recibo = []
                for ab in abonos_viejas:
                    try:
                        cxc_vieja = CuentaPorCobrar.objects.get(pk=ab['cxc_id'])
                        abonos_para_recibo.append({
                            'cxc': cxc_vieja,
                            'monto_aplicado': ab['monto_aplicado'],
                            'saldo_antes': ab['monto_aplicado'] + ab['saldo_restante'],
                            'saldo_despues': ab['saldo_restante'],
                            'origen_dinero': 'EFECTIVO' if ab.get('origen') == 'EFECTIVO' else 'SALDO_FAVOR'
                        })
                    except CuentaPorCobrar.DoesNotExist:
                        pass

                if monto_abono_registrado > 0 or saldo_favor_a_nueva > 0:
                    abonos_para_recibo.append({
                        'cxc': cxc,
                        'monto_aplicado': monto_abono_registrado,
                        'saldo_antes': self.total_principal,
                        'saldo_despues': saldo_restante,
                        'origen_dinero': 'SALDO_FAVOR' if saldo_favor_a_nueva > 0 else 'EFECTIVO'
                    })

                desglose = []
                for pago in self.pagos.all():
                    desglose.append({
                        'metodo_id': pago.metodo.id,
                        'metodo_nombre': pago.metodo.nombre,
                        'monto_pagado': float(pago.monto_pagado),
                        'monto_equivalente_principal': float(pago.monto_equivalente_principal),
                        'referencia': pago.referencia or ''
                    })

                monto_total_recibo = dinero_fisico + saldo_favor_usado + saldo_favor_a_nueva

                if abonos_para_recibo:
                    ReciboAbono.crear_desde_abonos(
                        cliente=cliente,
                        usuario=self.usuario,
                        tasa_cambio=self.tasa_cambio_historica,
                        monto_total=monto_total_recibo,
                        desglose_metodos=desglose,
                        origen='POS_VENTA',
                        abonos_list=abonos_para_recibo,
                        venta_origen=self,
                        sobrante=sobrante,
                        sesion_caja=self.sesion_caja,
                        referencia=f"Recibo desde Venta #{self.id}"
                    )
            
            # >>> FASE 1B/1.5: registrar el vuelto de la venta CONTADO <<<
            # Antes el excedente (pagos - total) NO se registraba en ningún lado:
            # el POS mostraba "VUELTO" pero el backend lo ignoraba y el cierre
            # daba faltante falso. Se asume que todo el excedente se entrega
            # físicamente en USD equivalente salvo que se envíe distribución.
            if self.tipo == 'CONTADO' and not usar_distribucion_vuelto:
                total_pagado_contado = sum(
                    pago.monto_equivalente_principal for pago in self.pagos.all()
                )
                vuelto_contado = max(Decimal('0.00'), total_pagado_contado - self.total_principal)
                self.vuelto_total_principal = vuelto_contado
                self.vuelto_entregado_principal = vuelto_contado
                self.vuelto_entregado_secundaria = Decimal('0.00')
                self.vuelto_aplicado_cxc_principal = Decimal('0.00')
                self.vuelto_a_saldo_favor_principal = Decimal('0.00')

            # 3. Cambiar estado
            self.estado = 'PROCESADA'
            self.save()

        return resultado

    def _procesar_distribucion_vuelto(self, distribucion, vuelto_total):
        """
        FASE 1.5 (Anexo A): el pago cubre la venta y el EXCEDENTE (vuelto) se
        distribuye según elección del cajero:
            ENTREGAR   → cambio físico (sale de la gaveta)
            CXC        → se aplica FIFO a deudas viejas (no sale de la gaveta)
            SALDO      → saldo a favor del cliente (no sale de la gaveta)
            MIXTO      → combinación

        Reglas:
        - La distribución asignada no puede exceder el vuelto_total (±$0.01).
        - Lo no asignado se aplica por defecto: CxC vieja → saldo a favor → efectivo.
        - Si el vuelto aplicable a CxC no encuentra deuda suficiente, el resto
          pasa a saldo a favor (o efectivo si la política no lo permite).
        - En este modo NO se usa el saldo a favor existente del cliente (quedan
          intactos) y NO se aplica el dinero a deudas viejas salvo el vuelto
          elegido: el pago cubre la venta nueva primero.
        - Respeta los toggles de ConfiguracionGlobal (Anexo C).

        Devuelve un dict con los campos extra para la respuesta de la API.
        """
        config = ConfiguracionGlobal.objects.first()
        permitir_cxc = config.permitir_vuelto_a_cxc if config else True
        permitir_saldo = config.permitir_vuelto_a_saldo_favor if config else True
        obligatorio_efectivo = config.vuelto_obligatorio_efectivo if config else False

        def D(valor):
            try:
                return Decimal(str(valor or '0'))
            except Exception:
                return Decimal('0.00')

        entregado_p = max(D(distribucion.get('entregado_principal')), Decimal('0.00'))
        entregado_s = max(D(distribucion.get('entregado_secundaria')), Decimal('0.00'))
        aplicado_cxc = max(D(distribucion.get('aplicado_cxc_principal')), Decimal('0.00'))
        saldo_favor = max(D(distribucion.get('saldo_favor_principal')), Decimal('0.00'))

        # --- Validaciones de política ---
        if obligatorio_efectivo and (aplicado_cxc > Decimal('0.00') or saldo_favor > Decimal('0.00')):
            raise ValueError("La política de la empresa exige que el vuelto se entregue solo en efectivo.")
        if aplicado_cxc > Decimal('0.00') and not permitir_cxc:
            raise ValueError("La política de la empresa no permite aplicar el vuelto a deudas (CxC).")
        if saldo_favor > Decimal('0.00') and not permitir_saldo:
            raise ValueError("La política de la empresa no permite guardar el vuelto como saldo a favor.")

        tasa = self.tasa_cambio_historica or Decimal('1')
        entregado_equiv = entregado_p + (entregado_s / tasa if tasa > 0 else Decimal('0'))
        asignado = entregado_equiv + aplicado_cxc + saldo_favor

        if asignado > vuelto_total + Decimal('0.01'):
            raise ValueError(
                f"La distribución del vuelto (${asignado:.2f}) excede el excedente real (${vuelto_total:.2f})."
            )

        # --- Lo no asignado → fallback: CxC vieja → saldo a favor → efectivo ---
        restante = vuelto_total - asignado
        if restante > Decimal('0.01'):
            hay_deudas = CuentaPorCobrar.objects.filter(
                cliente=self.cliente, estado__in=['PENDIENTE', 'VENCIDA']
            ).exclude(venta=self).exists()
            if permitir_cxc and hay_deudas:
                aplicado_cxc += restante
            elif permitir_saldo:
                saldo_favor += restante
            else:
                entregado_p += restante

        # --- Registrar en la venta ---
        self.vuelto_total_principal = vuelto_total
        self.vuelto_entregado_principal = entregado_p
        self.vuelto_entregado_secundaria = entregado_s
        self.vuelto_aplicado_cxc_principal = Decimal('0.00')
        self.vuelto_a_saldo_favor_principal = saldo_favor

        metodo_unico = self.pagos.first().metodo if self.pagos.count() == 1 else None
        abonos_viejas = []

        # --- 1) Vuelto aplicado a deudas viejas (FIFO) ---
        if aplicado_cxc > Decimal('0.00'):
            restante_cxc = aplicado_cxc
            viejas = CuentaPorCobrar.objects.filter(
                cliente=self.cliente, estado__in=['PENDIENTE', 'VENCIDA']
            ).exclude(venta=self).order_by('fecha_creacion', 'id')

            for cxc_vieja in viejas:
                if restante_cxc <= Decimal('0.00'):
                    break
                monto_aplicar = min(restante_cxc, cxc_vieja.saldo_pendiente)
                if monto_aplicar <= 0:
                    continue
                PagoCuentaCobrar.objects.create(
                    cuenta=cxc_vieja,
                    usuario=self.usuario,
                    monto_abono_principal=monto_aplicar,
                    tasa_cambio_pago=self.tasa_cambio_historica,
                    metodo=metodo_unico,
                    sesion_caja=self.sesion_caja,
                    origen='VUELTO_VENTA',
                    referencia=f"Vuelto Venta #{self.id}"
                )
                cxc_vieja.saldo_pendiente -= monto_aplicar
                if cxc_vieja.saldo_pendiente <= Decimal('0.00'):
                    cxc_vieja.saldo_pendiente = Decimal('0.00')
                    cxc_vieja.estado = 'PAGADA'
                cxc_vieja.save()
                restante_cxc -= monto_aplicar
                abonos_viejas.append({
                    'cxc_id': cxc_vieja.id,
                    'venta_id': cxc_vieja.venta.id if cxc_vieja.venta else None,
                    'monto_aplicado': monto_aplicar,
                    'saldo_restante': cxc_vieja.saldo_pendiente,
                    'estado': cxc_vieja.estado,
                    'origen': 'VUELTO_VENTA'
                })

            aplicado_real = aplicado_cxc - restante_cxc
            self.vuelto_aplicado_cxc_principal = aplicado_real

            if restante_cxc > Decimal('0.01'):
                # No había deuda vieja suficiente → saldo a favor (o efectivo)
                if permitir_saldo:
                    saldo_favor += restante_cxc
                    self.vuelto_a_saldo_favor_principal = saldo_favor
                else:
                    entregado_p += restante_cxc
                    self.vuelto_entregado_principal = entregado_p

        # --- 2) Saldo a favor ---
        if saldo_favor > Decimal('0.00'):
            self.cliente.saldo_a_favor += saldo_favor
            self.cliente.save(update_fields=['saldo_a_favor'])

        # --- 3) CxC nueva + recibo (solo crédito) ---
        resultado = {
            'abonos_cxc_viejas': abonos_viejas,
            'saldo_favor_usado': Decimal('0.00'),
            'saldo_favor_a_nueva': Decimal('0.00'),
            'sobrante_abono': saldo_favor,
            'saldo_restante': Decimal('0.00'),
            'estado_cxc': 'PAGADA',
            'vuelto_distribuido': True,
        }

        if self.tipo == 'CREDITO':
            cxc = CuentaPorCobrar.objects.create(
                venta=self,
                cliente=self.cliente,
                monto_total=self.total_principal,
                saldo_pendiente=Decimal('0.00'),
                estado='PAGADA',
                fecha_creacion=timezone.localtime(self.fecha).date()
            )
            PagoCuentaCobrar.objects.create(
                cuenta=cxc,
                usuario=self.usuario,
                monto_abono_principal=self.total_principal,
                tasa_cambio_pago=self.tasa_cambio_historica,
                metodo=metodo_unico,
                sesion_caja=self.sesion_caja,
                origen='COBRO_POS',
                referencia=f"Pago completo (con distribución de vuelto) - Venta #{self.id}"
            )

            abonos_para_recibo = []
            for ab in abonos_viejas:
                try:
                    cxc_vieja = CuentaPorCobrar.objects.get(pk=ab['cxc_id'])
                    abonos_para_recibo.append({
                        'cxc': cxc_vieja,
                        'monto_aplicado': ab['monto_aplicado'],
                        'saldo_antes': ab['monto_aplicado'] + ab['saldo_restante'],
                        'saldo_despues': ab['saldo_restante'],
                        'origen_dinero': 'EFECTIVO'
                    })
                except CuentaPorCobrar.DoesNotExist:
                    pass
            abonos_para_recibo.append({
                'cxc': cxc,
                'monto_aplicado': self.total_principal,
                'saldo_antes': self.total_principal,
                'saldo_despues': Decimal('0.00'),
                'origen_dinero': 'EFECTIVO'
            })

            desglose = []
            for pago in self.pagos.all():
                desglose.append({
                    'metodo_id': pago.metodo.id,
                    'metodo_nombre': pago.metodo.nombre,
                    'monto_pagado': float(pago.monto_pagado),
                    'monto_equivalente_principal': float(pago.monto_equivalente_principal),
                    'referencia': pago.referencia or ''
                })

            ReciboAbono.crear_desde_abonos(
                cliente=self.cliente,
                usuario=self.usuario,
                tasa_cambio=self.tasa_cambio_historica,
                monto_total=sum(p.monto_equivalente_principal for p in self.pagos.all()),
                desglose_metodos=desglose,
                origen='POS_VENTA',
                abonos_list=abonos_para_recibo,
                venta_origen=self,
                sobrante=saldo_favor,
                sesion_caja=self.sesion_caja,
                referencia=f"Recibo desde Venta #{self.id} (vuelto distribuido)"
            )

            deuda_total = CuentaPorCobrar.objects.filter(
                cliente=self.cliente, estado__in=['PENDIENTE', 'VENCIDA']
            ).exclude(venta=self).aggregate(total=models.Sum('saldo_pendiente'))['total'] or Decimal('0.00')
            resultado['deuda_total_cliente'] = deuda_total
            resultado['abono_nueva_cxc'] = self.total_principal
        else:
            resultado['abono_nueva_cxc'] = Decimal('0.00')
            resultado['deuda_total_cliente'] = Decimal('0.00')

        return resultado

    def anular_venta(self):
        """
        Anula la venta: reversa el inventario y elimina la CxC si existe.
        """
        with transaction.atomic():
            if self.estado != 'PROCESADA':
                raise ValueError("Solo se pueden anular ventas PROCESADAS.")

            # 1. Reversar inventario (Sumar lo que se había restado)
            for detalle in self.detalles.all():
                cantidad_reversar_base = detalle.cantidad_presentacion * detalle.presentacion.factor_conversion
                inventario = InventarioAlmacen.objects.get(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen
                )
                inventario.stock_actual_unidades_base += cantidad_reversar_base
                inventario.save()

            # 2. Anular la Cuenta por Cobrar SIN borrarla.
            #    Antes se hacía .delete() y el CASCADE se llevaba por delante
            #    todos los abonos (PagoCuentaCobrar) y con ellos la evidencia
            #    de que el cliente había pagado. Ahora la deuda se marca
            #    ANULADA con saldo cero y el historial de pagos se conserva.
            if hasattr(self, 'cuentaporcobrar'):
                cxc = self.cuentaporcobrar
                cxc.estado = 'ANULADA'
                cxc.saldo_pendiente = Decimal('0.00')
                cxc.save(update_fields=['estado', 'saldo_pendiente'])

            # 3. Cambiar estado
            self.estado = 'ANULADA'
            self.save()

class Compra(TransaccionBase):
    proveedor = models.ForeignKey(Proveedor, on_delete=models.RESTRICT)

    def __str__(self):
        return f"Compra #{self.id} - {self.proveedor.nombre} - {self.total_principal}"

    def _aplicar_movimientos_compra(self):
        """
        Lógica central de la compra:
        - Suma stock al inventario.
        - Crea CxP si es a crédito.
        No valida el estado; eso lo hace quien llame a este método.
        """
        # 1. Ingresar al inventario (Sumar)
        for detalle in self.detalles.all():
            cantidad_sumar_base = (
                detalle.cantidad_presentacion * detalle.presentacion.factor_conversion
            )

            inventario, created = InventarioAlmacen.objects.get_or_create(
                producto=detalle.presentacion.producto,
                almacen=self.almacen,
                defaults={"stock_actual_unidades_base": Decimal("0.00")},
            )

            inventario.stock_actual_unidades_base += cantidad_sumar_base
            inventario.save()

        # 2. Generar Cuenta por Pagar si es a CRÉDITO
        if self.tipo == "CREDITO":
            from .models import CuentaPorPagar

            CuentaPorPagar.objects.create(
                compra=self,
                proveedor=self.proveedor,
                monto_total=self.total_principal,
                saldo_pendiente=self.total_principal,
                estado="PENDIENTE",
            )

    def procesar_compra(self):
        """
        Procesa la entrada de mercancía: AUMENTA el inventario calculando las unidades base
        y genera la cuenta por pagar si es a crédito. Todo bajo transacción atómica.
        Se espera que se llame una sola vez.
        """
        with transaction.atomic():
            if self.estado != "BORRADOR":
                raise ValueError("Solo se pueden procesar compras en estado BORRADOR.")

            self._aplicar_movimientos_compra()

            # Cambiar estado
            self.estado = "PROCESADA"
            self.save()

    def anular_compra(self):
        """
        Anula la compra: REVERSA (resta) el inventario y elimina la CxP si existe.
        """
        from django.db import transaction

        with transaction.atomic():
            if self.estado != 'PROCESADA':
                raise ValueError("Solo se pueden anular compras PROCESADAS.")

            # 1. Reversar inventario (Restar lo que se había sumado)
            for detalle in self.detalles.all():
                cantidad_reversar_base = detalle.cantidad_presentacion * detalle.presentacion.factor_conversion
                inventario = InventarioAlmacen.objects.get(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen
                )
                inventario.stock_actual_unidades_base -= cantidad_reversar_base
                inventario.save()

            # 2. Eliminar o anular Cuenta por Pagar
            if hasattr(self, 'cuentaporpagar'):
                self.cuentaporpagar.delete()

            # 3. Cambiar estado
            self.estado = 'ANULADA'
            self.save()

class DetalleVenta(models.Model):
    venta = models.ForeignKey(Venta, on_delete=models.CASCADE, related_name='detalles')
    presentacion = models.ForeignKey(PresentacionProducto, on_delete=models.RESTRICT)
    cantidad_presentacion = models.DecimalField(max_digits=15, decimal_places=4)
    precio_unitario_aplicado = models.DecimalField(max_digits=15, decimal_places=4)
    porcentaje_impuesto_aplicado = models.DecimalField(max_digits=15, decimal_places=2)
    subtotal = models.DecimalField(max_digits=15, decimal_places=2)

class DetalleCompra(models.Model):
    compra = models.ForeignKey(Compra, on_delete=models.CASCADE, related_name='detalles')
    presentacion = models.ForeignKey(PresentacionProducto, on_delete=models.RESTRICT)
    cantidad_presentacion = models.DecimalField(max_digits=15, decimal_places=4)
    precio_unitario_aplicado = models.DecimalField(max_digits=15, decimal_places=4)
    porcentaje_impuesto_aplicado = models.DecimalField(max_digits=15, decimal_places=2)
    subtotal = models.DecimalField(max_digits=15, decimal_places=2)

class PagoVenta(models.Model):
    venta = models.ForeignKey(Venta, on_delete=models.CASCADE, related_name='pagos')
    metodo = models.ForeignKey(MetodoPago, on_delete=models.RESTRICT)
    monto_pagado = models.DecimalField(max_digits=15, decimal_places=2, help_text="Lo que entregó el cliente en la moneda del método")
    monto_equivalente_principal = models.DecimalField(max_digits=15, decimal_places=2, help_text="Equivalencia en USD para cuadrar")
    tasa_cambio_pago = models.DecimalField(max_digits=15, decimal_places=2)
    referencia = models.CharField(max_length=100, blank=True)

# ==============================================================================
# 5. CUENTAS Y CRÉDITOS
# ==============================================================================

class CuentaBase(models.Model):
    ESTADOS_CUENTA = (
        ('PENDIENTE', 'Pendiente'),
        ('PAGADA', 'Pagada'),
        ('VENCIDA', 'Vencida'),
        ('ANULADA', 'Anulada'),
    )
    monto_total = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_pendiente = models.DecimalField(max_digits=15, decimal_places=2)
    estado = models.CharField(max_length=15, choices=ESTADOS_CUENTA, default='PENDIENTE')
    # Fecha REAL del registro de la deuda (emisión). Es editable a propósito:
    # en el admin se puede corregir al agregar o modificar el registro, pero
    # jamás se recalcula al pagar ni se usa "hoy" como fallback.
    fecha_creacion = models.DateField(
        default=timezone.localdate,
        help_text="Fecha en que se registró esta deuda. Se puede cambiar al agregar o modificar el registro."
    )
    # Plazo/vencimiento (opcional). Ya NO se usa como fecha del registro.
    fecha_vencimiento = models.DateField(blank=True, null=True)

    class Meta:
        abstract = True
        ordering = ['fecha_creacion', 'id']

class CuentaPorCobrar(CuentaBase):
    # >>> MODIFICADO: venta es opcional para permitir deudas iniciales <<<
    # PROTECT: borrar una venta ya no puede arrastrar en cascada su CxC, sus
    # abonos y los recibos asociados. Si hace falta anular, se usa anular_venta().
    venta = models.OneToOneField(Venta, on_delete=models.PROTECT, null=True, blank=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE)
    # >>> NUEVO: distingue la deuda inicial de los créditos de ruta <<<
    es_deuda_inicial = models.BooleanField(
        default=False,
        help_text="Marca las deudas migradas del cliente (sin venta). Los créditos de ruta quedan en False."
    )

    def __str__(self):
        if self.venta:
            return f"CxC Venta #{self.venta.id} - Saldo: {self.saldo_pendiente}"
        if self.es_deuda_inicial:
            return f"CxC Deuda Inicial - {self.cliente.nombre} - Saldo: {self.saldo_pendiente}"
        return f"CxC Crédito de Ruta - {self.cliente.nombre} - Saldo: {self.saldo_pendiente}"

class CuentaPorPagar(CuentaBase):
    # PROTECT: borrar una compra ya no puede arrastrar en cascada su CxP, sus
    # pagos y los recibos asociados. Si hace falta anular, se usa anular_compra().
    compra = models.OneToOneField(Compra, on_delete=models.PROTECT)
    proveedor = models.ForeignKey(Proveedor, on_delete=models.CASCADE)

    def __str__(self):
        return f"CxP Compra #{self.compra.id} - Saldo: {self.saldo_pendiente}"


# ==============================================================================
# 5.5. HISTORIAL DE PAGOS / ABONOS
# ==============================================================================

class PagoBase(models.Model):
    """
    Modelo abstracto para reutilizar la lógica de pagos a deudas.
    """
    # >>> FASE 1A: método en que se entregó el dinero (null en históricos) <<<
    # Sin esto es imposible cuadrar el cierre de caja por método de pago.
    metodo = models.ForeignKey(
        MetodoPago, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="Método de pago con que se entregó el dinero (null en registros históricos)"
    )
    # Fecha del abono: editable para poder corregir registros desde el admin.
    # Por defecto toma el momento del registro (antes era auto_now_add, inmutable).
    fecha = models.DateTimeField(
        default=timezone.now,
        help_text="Fecha y hora del abono. Se puede corregir en el admin si se registró mal."
    )
    # Cuánto de la deuda en moneda principal (ej. USD) se está cancelando con este abono
    monto_abono_principal = models.DecimalField(max_digits=15, decimal_places=2)
    # Cuánto entregó físicamente en moneda secundaria (ej. BS), si aplica
    monto_entregado_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    # La tasa del día en que vino a pagar, vital para auditorías futuras
    tasa_cambio_pago = models.DecimalField(max_digits=15, decimal_places=2)
    referencia = models.CharField(max_length=100, blank=True, help_text="Ej. Efectivo, Zelle, Transferencia #123")

    class Meta:
        abstract = True

class PagoCuentaCobrar(PagoBase):
    # PROTECT: un abono nunca debe desaparecer porque se borre la cuenta.
    # Es evidencia de dinero recibido y debe conservarse.
    cuenta = models.ForeignKey(CuentaPorCobrar, on_delete=models.PROTECT, related_name='pagos')
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT, help_text="Cajero que recibió el pago")
    # >>> FASE 1A: sesión de caja en la que se recibió este abono <<<
    # null si fue registrado por admin/offline (no suma al arqueo de ningún turno).
    sesion_caja = models.ForeignKey(
        SesionCaja, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='abonos_cxc',
        help_text="Sesión de caja en la que se recibió este abono (null si fue por admin/offline)"
    )
    # >>> FASE 1A: origen del abono. CRÍTICO para evitar doble conteo <<<
    # COBRO_POS: dinero ya contado en Venta.pagos (PagoVenta) -> NO debe sumarse
    #            otra vez como "cobrado" en el cierre (bug de doble conteo).
    # SALDO_FAVOR: no fue dinero físico/electrónico del turno.
    ORIGENES = (
        ('COBRO_POS', 'Cobro desde POS (dinero ya contado como PagoVenta)'),
        ('ABONO_CXC', 'Abono directo a CxC'),
        ('ABONO_MASIVO', 'Abono masivo desde módulo Clientes'),
        ('RUTA_MERCADO', 'Cobranza en Ruta de Mercado'),
        ('VUELTO_VENTA', 'Vuelto de venta aplicado a deuda vieja'),
        ('SALDO_FAVOR', 'Pagado con saldo a favor del cliente'),
        ('OTRO', 'Otro origen (registros históricos / admin)'),
    )
    origen = models.CharField(max_length=20, choices=ORIGENES, default='OTRO')

    def __str__(self):
        return f"Abono a CxC #{self.cuenta.id} - Monto: {self.monto_abono_principal}"

    def procesar_pago(self):
        """Aplica el abono a la cuenta del cliente y actualiza su estado."""
        from django.db import transaction
        with transaction.atomic():
            if self.cuenta.estado == 'ANULADA':
                raise ValueError("Esta cuenta fue anulada y no admite abonos.")
            if self.cuenta.estado == 'PAGADA':
                raise ValueError("Esta cuenta ya está totalmente pagada.")

            if self.monto_abono_principal > self.cuenta.saldo_pendiente:
                raise ValueError("El monto del abono no puede ser mayor al saldo pendiente.")

            # Descontar el saldo
            self.cuenta.saldo_pendiente -= self.monto_abono_principal

            # Si el saldo llega a 0, cambiamos el estado
            if self.cuenta.saldo_pendiente <= Decimal('0.00'):
                self.cuenta.saldo_pendiente = Decimal('0.00')
                self.cuenta.estado = 'PAGADA'

            self.cuenta.save()

class PagoCuentaPagar(PagoBase):
    cuenta = models.ForeignKey(CuentaPorPagar, on_delete=models.CASCADE, related_name='pagos')
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT, help_text="Usuario que emitió el pago")
    # >>> FASE 1A: paridad con PagoCuentaCobrar (trazabilidad de caja) <<<
    sesion_caja = models.ForeignKey(
        SesionCaja, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='pagos_cxp',
        help_text="Sesión de caja de la que salió este pago (null si fue por admin/offline)"
    )

    def __str__(self):
        return f"Abono a CxP #{self.cuenta.id} - Monto: {self.monto_abono_principal}"

    def procesar_pago(self):
        """Aplica el abono a la deuda con el proveedor y actualiza el estado."""
        from django.db import transaction
        with transaction.atomic():
            if self.cuenta.estado == 'PAGADA':
                raise ValueError("Esta deuda ya está saldada.")

            if self.monto_abono_principal > self.cuenta.saldo_pendiente:
                raise ValueError("El pago no puede superar la deuda actual.")

            self.cuenta.saldo_pendiente -= self.monto_abono_principal

            if self.cuenta.saldo_pendiente <= Decimal('0.00'):
                self.cuenta.saldo_pendiente = Decimal('0.00')
                self.cuenta.estado = 'PAGADA'

            self.cuenta.save()

# nucleo/models.py

# ==============================================================================
# 6. MODELOS DE EGRESOS (GASTOS, DONACIONES Y CONSUMO)
# ==============================================================================

class ConceptoEgreso(models.Model):
    TIPOS = (
        ('OPERATIVO', 'Gasto Operativo (Servicios, Limpieza, etc)'),
        ('NOMINA', 'Pago de Nómina / Adelantos'),
        ('INTERNO', 'Consumo Interno (Uso del negocio)'),
        ('DONACION', 'Donación / Cortesía'),
        ('OTRO', 'Otro tipo de salida'),
    )
    nombre = models.CharField(max_length=100, unique=True)
    tipo = models.CharField(max_length=20, choices=TIPOS, default='OPERATIVO')
    activo = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Concepto de Egreso"
        verbose_name_plural = "Conceptos de Egresos"

    def __str__(self):
        return f"{self.nombre} ({self.get_tipo_display()})"

class EgresoCaja(models.Model):
    """Registro de salida de dinero físico de la gaveta."""
    sesion_caja = models.ForeignKey('SesionCaja', on_delete=models.CASCADE, related_name='egresos_efectivo')
    concepto = models.ForeignKey(ConceptoEgreso, on_delete=models.RESTRICT)
    usuario = models.ForeignKey('Usuario', on_delete=models.RESTRICT)
    fecha = models.DateTimeField(auto_now_add=True)

    # Monto en la moneda que se extrajo
    monto_extraido = models.DecimalField(max_digits=15, decimal_places=2)
    moneda_extraida = models.CharField(max_length=15, choices=(('PRINCIPAL', 'USD'), ('SECUNDARIA', 'BS')))

    # Equivalencia contable para el descuadre en USD
    monto_equivalente_principal = models.DecimalField(max_digits=15, decimal_places=2)
    tasa_cambio_momento = models.DecimalField(max_digits=15, decimal_places=2)

    observacion = models.TextField(blank=True, help_text="Ej: Pago de botellón de agua")

    def __str__(self):
        return f"Egreso #{self.id} - {self.monto_extraido} {self.moneda_extraida}"

class EgresoInventario(models.Model):
    """Cabecera para salida de productos sin venta (Donaciones o Consumo Interno)."""
    ESTADOS = (('BORRADOR', 'Borrador'), ('PROCESADO', 'Procesado'), ('ANULADO', 'Anulado'))

    concepto = models.ForeignKey(ConceptoEgreso, on_delete=models.RESTRICT)
    almacen = models.ForeignKey('Almacen', on_delete=models.RESTRICT)
    usuario = models.ForeignKey('Usuario', on_delete=models.RESTRICT)
    fecha = models.DateTimeField(default=timezone.now)
    estado = models.CharField(max_length=15, choices=ESTADOS, default='BORRADOR')

    total_costo_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    observacion = models.TextField(blank=True)

    class Meta:
        verbose_name = "Egreso de Inventario"
        verbose_name_plural = "Egresos de Inventario"

    def procesar_egreso(self):
        """Descuenta stock y bloquea el documento."""
        with transaction.atomic():
            if self.estado != 'BORRADOR':
                raise ValueError("Solo se pueden procesar egresos en estado BORRADOR.")

            for detalle in self.detalles.all():
                cant_base = detalle.cantidad * detalle.presentacion.factor_conversion

                inv, _ = InventarioAlmacen.objects.get_or_create(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen
                )

                if inv.stock_actual_unidades_base < cant_base:
                    raise ValueError(f"Stock insuficiente para egreso: {detalle.presentacion.producto.nombre}")

                inv.stock_actual_unidades_base -= cant_base
                inv.save()

            self.estado = 'PROCESADO'
            self.save()

class DetalleEgresoInventario(models.Model):
    egreso = models.ForeignKey(EgresoInventario, on_delete=models.CASCADE, related_name='detalles')
    presentacion = models.ForeignKey('PresentacionProducto', on_delete=models.RESTRICT)
    cantidad = models.DecimalField(max_digits=15, decimal_places=4)

    # Registramos el costo para saber cuánto dinero "salió" en mercancía
    costo_unitario_aplicado = models.DecimalField(max_digits=15, decimal_places=2)
    subtotal_costo = models.DecimalField(max_digits=15, decimal_places=2)

class BorradorFactura(models.Model):
    carrito_json = models.JSONField(default=list)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE)
    cajero = models.ForeignKey(Usuario, on_delete=models.CASCADE, null=True, blank=True)
    nombre = models.CharField(max_length=100, blank=True)
    total_principal = models.DecimalField(max_digits=15, decimal_places=2)
    total_secundaria = models.DecimalField(max_digits=15, decimal_places=2)
    tasa_cambio = models.DecimalField(max_digits=15, decimal_places=2)
    creado_el = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creado_el']
        verbose_name = "Borrador de Factura"
        verbose_name_plural = "Borradores de Facturas"

    def __str__(self):
        return f"Borrador #{self.id} - {self.cliente.nombre}"

# ==============================================================================
# 7. RUTAS DE MERCADO (Venta Ambulante / Consignación)
# ==============================================================================

class RutaMercado(models.Model):
    ESTADOS = (
        ('BORRADOR', 'Borrador'),
        ('CERRADA', 'Cerrada'),
    )

    fecha = models.DateTimeField(default=timezone.now)
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT)
    estado = models.CharField(max_length=15, choices=ESTADOS, default='BORRADOR')
    almacen = models.ForeignKey(Almacen, on_delete=models.RESTRICT)

    # Tasa histórica del día de la ruta (crítico para cuadre)
    tasa_cambio = models.DecimalField(max_digits=15, decimal_places=2)

    # Totales de productos vendidos
    total_venta_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_venta_usd = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Pagos recibidos en la ruta
    total_efectivo_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_pago_movil_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total_punto_venta_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Cobranzas = pagos de deudas anteriores (no es venta del día)
    total_cobranzas_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Créditos nuevos = fiado en esta ruta
    total_creditos_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Gastos de la ruta
    total_gastos_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Cuadre
    recaudado_esperado_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    recaudado_real_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    diferencia_bs = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Momento en que se congelaron costo/utilidad de los detalles (al cerrar).
    # Si está vacío, la ruta sigue en borrador y la rentabilidad se calcula en vivo.
    costo_congelado_el = models.DateTimeField(null=True, blank=True)

    observacion = models.TextField(blank=True)

    class Meta:
        ordering = ['-fecha']
        verbose_name = "Ruta de Mercado"
        verbose_name_plural = "Rutas de Mercado"

    def __str__(self):
        return f"Ruta #{self.id} - {self.fecha.strftime('%d/%m/%Y')} - {self.estado}"

    @property
    def total_pagos_recibidos_bs(self):
        """
        Total de pagos de la ruta, sumando TODOS los métodos (no solo efectivo,
        móvil y punto) e incluyendo los ajustes negativos. Un monto negativo
        representa efectivo llevado a la ruta que no es de la venta.
        """
        return sum((p.monto_bs for p in self.pagos.all()), Decimal('0.00'))

    def calcular_totales(self):
        """Recalcula totales desde los detalles y pagos."""
        # Productos
        total_bs = Decimal('0.00')
        total_usd = Decimal('0.00')
        for d in self.detalles.all():
            total_bs += d.subtotal_bs
            total_usd += d.subtotal_usd
        self.total_venta_bs = total_bs
        self.total_venta_usd = total_usd

        # Pagos
        pagos = self.pagos.all()
        self.total_efectivo_bs = sum(p.monto_bs for p in pagos if p.metodo and 'efectivo' in p.metodo.nombre.lower()) or Decimal('0.00')
        self.total_pago_movil_bs = sum(p.monto_bs for p in pagos if p.metodo and 'movil' in p.metodo.nombre.lower()) or Decimal('0.00')
        self.total_punto_venta_bs = sum(p.monto_bs for p in pagos if p.metodo and 'punto' in p.metodo.nombre.lower()) or Decimal('0.00')

        # Créditos
        self.total_creditos_bs = sum(c.monto_bs for c in self.creditos.all()) or Decimal('0.00')

        # Gastos
        self.total_gastos_bs = sum(g.monto_bs for g in self.gastos.all()) or Decimal('0.00')

        # ═══════════════════════════════════════════════════════
        # CUADRE DE RUTA: 3 NÚMEROS
        # ═══════════════════════════════════════════════════════
        # VENTA           = total_venta_bs
        # TOTAL RECAUDADO = Pagos + Créditos + Gastos - Cobranzas
        # DIFERENCIA      = Total Recaudado - Venta
        # ═══════════════════════════════════════════════════════
        total_recaudado = (
            self.total_pagos_recibidos_bs
            + self.total_creditos_bs
            + self.total_gastos_bs
            - self.total_cobranzas_bs
        )

        self.recaudado_esperado_bs = self.total_venta_bs   # El "esperado" es la venta total
        self.recaudado_real_bs = total_recaudado           # Lo realmente recaudado
        self.diferencia_bs = total_recaudado - self.total_venta_bs

    def cerrar_ruta(self):
        """
        Procesa el cierre: descuenta inventario, congela costo/utilidad,
        crea las CxC de los créditos (aplicando saldo a favor) y bloquea edición.
        """
        from django.db import transaction

        with transaction.atomic():
            if self.estado == 'CERRADA':
                raise ValueError("La ruta ya está cerrada.")

            self.calcular_totales()

            # 1. Descontar del inventario SOLO lo vendido (salida - entrada)
            for detalle in self.detalles.select_related('presentacion'):
                cantidad_vendida = detalle.cantidad_vendida
                if cantidad_vendida <= Decimal('0.00'):
                    continue

                inventario, _ = InventarioAlmacen.objects.get_or_create(
                    producto=detalle.presentacion.producto,
                    almacen=self.almacen,
                    defaults={'stock_actual_unidades_base': Decimal('0.00')}
                )

                # Convertir cantidad vendida a unidades base
                cantidad_base = cantidad_vendida * detalle.presentacion.factor_conversion

                if inventario.stock_actual_unidades_base < cantidad_base:
                    raise ValueError(
                        f"Stock insuficiente para '{detalle.presentacion}'. "
                        f"Disponible: {inventario.stock_actual_unidades_base}, "
                        f"Requerido: {cantidad_base}"
                    )

                inventario.stock_actual_unidades_base -= cantidad_base
                inventario.save()

            # 2. Congelar costo, utilidad y margen de cada detalle.
            #    Se usa el costo vigente AL CERRAR. Reabrir limpia estos campos.
            for detalle in self.detalles.select_related('presentacion'):
                cantidad = detalle.cantidad_vendida
                costo_unit = detalle.presentacion.costo_presentacion or Decimal('0.00')
                costo_total = (cantidad * costo_unit).quantize(Decimal('0.01'))
                venta_usd = (
                    (detalle.subtotal_bs / self.tasa_cambio).quantize(Decimal('0.01'))
                    if self.tasa_cambio > 0 else Decimal('0.00')
                )
                utilidad = (venta_usd - costo_total).quantize(Decimal('0.01'))
                margen = (
                    ((utilidad / venta_usd) * Decimal('100')).quantize(Decimal('0.01'))
                    if venta_usd > 0 else Decimal('0.00')
                )

                detalle.costo_unitario_usd = Decimal(costo_unit).quantize(Decimal('0.0001'))
                detalle.costo_total_usd = costo_total
                detalle.utilidad_usd = utilidad
                detalle.margen_porcentaje = margen
                detalle.save(update_fields=[
                    'costo_unitario_usd', 'costo_total_usd',
                    'utilidad_usd', 'margen_porcentaje'
                ])

            self.costo_congelado_el = timezone.now()

            # 3. Crear Cuentas por Cobrar por cada crédito, aplicando el saldo
            #    a favor del cliente antes de dejar la deuda pendiente.
            fecha_ruta = (
                timezone.localtime(self.fecha).date() if self.fecha else timezone.localdate()
            )

            for credito in self.creditos.select_related('cliente'):
                if credito.cuenta_cobrar_id:
                    continue  # Ya fue creada

                monto_usd = (
                    (credito.monto_bs / self.tasa_cambio).quantize(Decimal('0.01'))
                    if self.tasa_cambio > 0 else Decimal('0.00')
                )

                # Bloquear el cliente para evitar condiciones de carrera si hay
                # varios créditos del mismo cliente en la misma ruta.
                cliente = Cliente.objects.select_for_update().get(pk=credito.cliente_id)
                saldo_favor = cliente.saldo_a_favor or Decimal('0.00')

                # Aplicar primero el saldo a favor del cliente (si existe).
                aplicar = min(saldo_favor, monto_usd)
                saldo_pendiente = (monto_usd - aplicar).quantize(Decimal('0.01'))

                # monto_total refleja la deuda REAL que queda tras aplicar el
                # saldo a favor, no el monto bruto del crédito. Así no queda
                # una CxC "deudora" por el monto completo cuando el cliente
                # ya pagó parte (o todo) con su saldo a favor.
                cxc = CuentaPorCobrar.objects.create(
                    venta=None,  # Crédito de ruta: deuda sin venta asociada
                    es_deuda_inicial=False,
                    cliente=cliente,
                    monto_total=saldo_pendiente,
                    saldo_pendiente=saldo_pendiente,
                    estado='PAGADA' if saldo_pendiente <= Decimal('0.00') else 'PENDIENTE',
                    fecha_creacion=fecha_ruta,
                )

                if aplicar > Decimal('0.00'):
                    PagoCuentaCobrar.objects.create(
                        cuenta=cxc,
                        usuario=self.usuario,
                        fecha=self.fecha,
                        monto_abono_principal=aplicar,
                        monto_entregado_secundaria=Decimal('0.00'),
                        tasa_cambio_pago=self.tasa_cambio,
                        metodo=None,
                        sesion_caja=None,
                        origen='SALDO_FAVOR',
                        referencia='Saldo a favor aplicado al crédito de ruta',
                    )

                    # Reducir el saldo a favor del cliente por lo consumido.
                    nuevo_saldo_favor = saldo_favor - aplicar
                    if nuevo_saldo_favor < Decimal('0.00'):
                        nuevo_saldo_favor = Decimal('0.00')
                    cliente.saldo_a_favor = nuevo_saldo_favor
                    cliente.save(update_fields=['saldo_a_favor'])

                    ReciboAbono.crear_desde_abonos(
                        cliente=cliente,
                        usuario=self.usuario,
                        fecha=self.fecha,
                        tasa_cambio=self.tasa_cambio,
                        monto_total=aplicar,
                        desglose_metodos=[{
                            'metodo_id': None,
                            'moneda': 'SALDO_FAVOR',
                            'monto_pagado': float(aplicar),
                            'monto_equivalente_usd': float(aplicar),
                            'referencia': 'Saldo a favor aplicado al crédito de ruta',
                        }],
                        origen='RUTA_MERCADO',
                        abonos_list=[{
                            'cxc': cxc,
                            'monto_aplicado': aplicar,
                            'saldo_antes': monto_usd,
                            'saldo_despues': saldo_pendiente,
                            'origen_dinero': 'SALDO_FAVOR',
                        }],
                        sesion_caja=None,
                        referencia=f"Saldo a favor aplicado al crédito de ruta #{credito.id}",
                    )

                credito.cuenta_cobrar = cxc
                credito.save(update_fields=['cuenta_cobrar'])

            # 4. Cambiar estado
            self.estado = 'CERRADA'
            self.save()

class RutaMercadoDetalle(models.Model):
    ruta = models.ForeignKey(RutaMercado, on_delete=models.CASCADE, related_name='detalles')
    presentacion = models.ForeignKey(PresentacionProducto, on_delete=models.RESTRICT)

    cantidad_salida = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    cantidad_entrada = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    precio_venta_bs = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))

    # Rentabilidad congelada al cerrar la ruta. Se guarda con el costo vigente
    # en ese momento para que un cambio posterior de costo no altere el histórico.
    costo_unitario_usd = models.DecimalField(max_digits=15, decimal_places=4, null=True, blank=True)
    costo_total_usd = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    utilidad_usd = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    margen_porcentaje = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)

    class Meta:
        verbose_name = "Detalle de Ruta"
        verbose_name_plural = "Detalles de Ruta"

    @property
    def cantidad_vendida(self):
        vendido = self.cantidad_salida - self.cantidad_entrada
        return vendido if vendido > Decimal('0.00') else Decimal('0.00')

    @property
    def precio_venta_usd(self):
        if self.ruta.tasa_cambio > 0:
            return self.precio_venta_bs / self.ruta.tasa_cambio
        return Decimal('0.00')

    @property
    def subtotal_bs(self):
        return self.cantidad_vendida * self.precio_venta_bs

    @property
    def subtotal_usd(self):
        return self.cantidad_vendida * self.precio_venta_usd


class RutaMercadoCredito(models.Model):
    ruta = models.ForeignKey(RutaMercado, on_delete=models.CASCADE, related_name='creditos')
    cliente = models.ForeignKey(Cliente, on_delete=models.RESTRICT)
    monto_bs = models.DecimalField(max_digits=15, decimal_places=2)
    descripcion = models.CharField(max_length=200, blank=True)

    # Se vincula automáticamente al cerrar la ruta
    cuenta_cobrar = models.ForeignKey(
        CuentaPorCobrar, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='origen_ruta'
    )

    class Meta:
        verbose_name = "Crédito de Ruta"
        verbose_name_plural = "Créditos de Ruta"

    def __str__(self):
        return f"Crédito {self.cliente.nombre} - BS {self.monto_bs}"


class RutaMercadoPago(models.Model):
    ruta = models.ForeignKey(RutaMercado, on_delete=models.CASCADE, related_name='pagos')
    metodo = models.ForeignKey(MetodoPago, on_delete=models.RESTRICT)
    monto_bs = models.DecimalField(max_digits=15, decimal_places=2)
    monto_usd_equivalente = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    referencia = models.CharField(max_length=100, blank=True)

    class Meta:
        verbose_name = "Pago de Ruta"
        verbose_name_plural = "Pagos de Ruta"


class RutaMercadoGasto(models.Model):
    ruta = models.ForeignKey(RutaMercado, on_delete=models.CASCADE, related_name='gastos')
    concepto = models.ForeignKey(ConceptoEgreso, on_delete=models.RESTRICT)
    monto_bs = models.DecimalField(max_digits=15, decimal_places=2)
    descripcion = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name = "Gasto de Ruta"
        verbose_name_plural = "Gastos de Ruta"


# ==============================================================================
# 8. TOMA FÍSICA DE INVENTARIO Y AJUSTES
# ==============================================================================

class TomaFisica(models.Model):
    ESTADOS = (
        ('BORRADOR', 'Borrador'),
        ('PROCESADO', 'Procesado'),
        ('ANULADO', 'Anulado'),
    )
    TIPOS = (
        ('COMPLETO', 'Inventario Completo'),
        ('MUESTRA_ALEATORIA', 'Muestra Aleatoria'),
        ('POR_PRODUCTO', 'Por Productos Seleccionados'),
        ('EXCEL', 'Carga desde Excel'),
    )

    almacen = models.ForeignKey(Almacen, on_delete=models.RESTRICT)
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_cierre = models.DateTimeField(blank=True, null=True)
    estado = models.CharField(max_length=15, choices=ESTADOS, default='BORRADOR')
    tipo = models.CharField(max_length=20, choices=TIPOS, default='COMPLETO')
    cantidad_muestra = models.PositiveIntegerField(default=0, help_text="Solo aplica para MUESTRA_ALEATORIA")
    total_esperado = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    total_fisico = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    diferencia_total = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    observacion = models.TextField(blank=True)

    class Meta:
        ordering = ['-fecha_creacion']
        verbose_name = "Toma Física"
        verbose_name_plural = "Tomas Físicas"

    def __str__(self):
        return f"Toma #{self.id} - {self.almacen.nombre} ({self.get_tipo_display()})"

    def calcular_totales(self):
        """Recalcula totales desde los detalles."""
        esperado = Decimal('0.0000')
        fisico = Decimal('0.0000')
        for d in self.detalles.all():
            esperado += d.stock_teorico * d.costo_unitario_snapshot
            fisico += (d.stock_fisico or Decimal('0.0000')) * d.costo_unitario_snapshot
        self.total_esperado = esperado
        self.total_fisico = fisico
        self.diferencia_total = fisico - esperado

    def procesar_toma(self):
        """
        Procesa la toma física:
        - Crea AjusteInventario.
        - Aplica movimientos de stock (entrada/salida).
        - Bloquea la toma.
        """
        from django.db import transaction
        with transaction.atomic():
            if self.estado != 'BORRADOR':
                raise ValueError("Solo se pueden procesar tomas en estado BORRADOR.")

            config = ConfiguracionGlobal.objects.first()
            permitir_negativo = config.permitir_stock_negativo if config else False

            # Crear AjusteInventario
            ajuste = AjusteInventario.objects.create(
                toma_fisica=self,
                almacen=self.almacen,
                usuario=self.usuario,
                estado='BORRADOR',
                observacion=f"Generado automáticamente desde Toma Física #{self.id}"
            )

            total_costo_ajuste = Decimal('0.0000')

            for detalle in self.detalles.all():
                diferencia = (detalle.stock_fisico or Decimal('0.0000')) - detalle.stock_teorico

                if diferencia == 0:
                    continue

                tipo_ajuste = 'ENTRADA' if diferencia > 0 else 'SALIDA'
                cantidad_abs = abs(diferencia)
                costo = detalle.costo_unitario_snapshot
                subtotal = cantidad_abs * costo

                # Validar stock para salidas
                if tipo_ajuste == 'SALIDA':
                    inventario = InventarioAlmacen.objects.filter(
                        producto=detalle.producto,
                        almacen=self.almacen
                    ).first()

                    stock_actual = inventario.stock_actual_unidades_base if inventario else Decimal('0.0000')

                    if not permitir_negativo and stock_actual < cantidad_abs:
                        raise ValueError(
                            f"Stock insuficiente para ajustar '{detalle.producto.nombre}'. "
                            f"Disponible: {stock_actual}, Requerido: {cantidad_abs}"
                        )

                # Aplicar movimiento de inventario
                inventario, _ = InventarioAlmacen.objects.get_or_create(
                    producto=detalle.producto,
                    almacen=self.almacen,
                    defaults={'stock_actual_unidades_base': Decimal('0.0000')}
                )

                if tipo_ajuste == 'ENTRADA':
                    inventario.stock_actual_unidades_base += cantidad_abs
                else:
                    inventario.stock_actual_unidades_base -= cantidad_abs
                inventario.save()

                # Crear detalle del ajuste
                DetalleAjusteInventario.objects.create(
                    ajuste=ajuste,
                    producto=detalle.producto,
                    cantidad_ajustada=diferencia,  # Positivo o negativo
                    costo_unitario_aplicado=costo,
                    subtotal_costo=subtotal,
                    tipo_ajuste=tipo_ajuste
                )

                total_costo_ajuste += subtotal

            # Finalizar ajuste
            ajuste.total_costo_ajuste = total_costo_ajuste
            ajuste.estado = 'PROCESADO'
            ajuste.save()

            # Finalizar toma
            self.calcular_totales()
            self.estado = 'PROCESADO'
            self.fecha_cierre = timezone.now()
            self.save()

    def anular_toma(self):
        """
        Anula la toma. Si ya fue procesada, revierte los movimientos de stock.
        """
        from django.db import transaction
        with transaction.atomic():
            if self.estado == 'ANULADO':
                raise ValueError("La toma ya está anulada.")

            # Si fue procesada, revertir ajustes
            if self.estado == 'PROCESADO':
                try:
                    ajuste = self.ajusteinventario
                except AjusteInventario.DoesNotExist:
                    ajuste = None

                if ajuste and ajuste.estado == 'PROCESADO':
                    for detalle in ajuste.detalles.all():
                        inventario = InventarioAlmacen.objects.filter(
                            producto=detalle.producto,
                            almacen=self.almacen
                        ).first()

                        if inventario:
                            # Revertir: si fue entrada, restar; si fue salida, sumar
                            if detalle.tipo_ajuste == 'ENTRADA':
                                inventario.stock_actual_unidades_base -= abs(detalle.cantidad_ajustada)
                            else:
                                inventario.stock_actual_unidades_base += abs(detalle.cantidad_ajustada)
                            inventario.save()

                    ajuste.estado = 'ANULADO'
                    ajuste.save()

            self.estado = 'ANULADO'
            self.save()


class DetalleTomaFisica(models.Model):
    toma_fisica = models.ForeignKey(TomaFisica, on_delete=models.CASCADE, related_name='detalles')
    producto = models.ForeignKey(Producto, on_delete=models.RESTRICT)
    presentacion = models.ForeignKey(PresentacionProducto, on_delete=models.RESTRICT, null=True, blank=True)
    stock_teorico = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    stock_fisico = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    costo_unitario_snapshot = models.DecimalField(max_digits=15, decimal_places=4, default=Decimal('0.0000'))
    observacion_linea = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name = "Detalle de Toma Física"
        verbose_name_plural = "Detalles de Toma Física"

    @property
    def diferencia(self):
        return (self.stock_fisico or Decimal('0.0000')) - self.stock_teorico

    @property
    def subtotal_diferencia(self):
        return self.diferencia * self.costo_unitario_snapshot

    def __str__(self):
        return f"{self.producto.nombre} - Teórico: {self.stock_teorico} | Físico: {self.stock_fisico}"


class AjusteInventario(models.Model):
    ESTADOS = (
        ('BORRADOR', 'Borrador'),
        ('PROCESADO', 'Procesado'),
        ('ANULADO', 'Anulado'),
    )

    toma_fisica = models.OneToOneField(TomaFisica, on_delete=models.CASCADE, related_name='ajusteinventario', null=True, blank=True)
    almacen = models.ForeignKey(Almacen, on_delete=models.RESTRICT)
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT)
    fecha = models.DateTimeField(auto_now_add=True)
    estado = models.CharField(max_length=15, choices=ESTADOS, default='BORRADOR')
    total_costo_ajuste = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    observacion = models.TextField(blank=True)

    class Meta:
        ordering = ['-fecha']
        verbose_name = "Ajuste de Inventario"
        verbose_name_plural = "Ajustes de Inventario"

    def __str__(self):
        origen = f"(Toma #{self.toma_fisica.id})" if self.toma_fisica else "(Manual)"
        return f"Ajuste #{self.id} {origen} - {self.estado}"


class DetalleAjusteInventario(models.Model):
    TIPOS = (
        ('ENTRADA', 'Entrada de Stock'),
        ('SALIDA', 'Salida de Stock'),
    )

    ajuste = models.ForeignKey(AjusteInventario, on_delete=models.CASCADE, related_name='detalles')
    producto = models.ForeignKey(Producto, on_delete=models.RESTRICT)
    cantidad_ajustada = models.DecimalField(max_digits=15, decimal_places=4, help_text="Positivo=entrada, Negativo=salida")
    costo_unitario_aplicado = models.DecimalField(max_digits=15, decimal_places=4)
    subtotal_costo = models.DecimalField(max_digits=15, decimal_places=2)
    tipo_ajuste = models.CharField(max_length=10, choices=TIPOS)

    class Meta:
        verbose_name = "Detalle de Ajuste"
        verbose_name_plural = "Detalles de Ajuste"

    def __str__(self):
        signo = "+" if self.tipo_ajuste == 'ENTRADA' else ""
        return f"{self.producto.nombre}: {signo}{self.cantidad_ajustada} ({self.tipo_ajuste})"

# ==============================================================================
# 9. RECIBOS DE ABONO (Unificación de pagos)
# ==============================================================================

class ReciboAbono(models.Model):
    """
    Representa el acto físico de pago. Un recibo = un momento en que el cliente entregó dinero.
    Puede abonar 1 o N facturas (deudas) en ese mismo acto.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.RESTRICT, related_name='recibos')
    usuario = models.ForeignKey(Usuario, on_delete=models.RESTRICT, help_text="Cajero que recibió el pago")
    # Fecha del recibo: editable para poder corregir registros desde el admin.
    fecha = models.DateTimeField(
        default=timezone.now,
        help_text="Fecha y hora del recibo. Se puede corregir en el admin si se registró mal."
    )
    
    monto_total_entregado = models.DecimalField(max_digits=15, decimal_places=2)
    desglose_metodos = models.JSONField(default=list, help_text="Lista de métodos usados en este recibo")
    tasa_cambio = models.DecimalField(max_digits=15, decimal_places=2)
    sobrante_a_favor = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    referencia = models.CharField(max_length=200, blank=True)
    # Clave de idempotencia enviada por el frontend. Es la barrera definitiva
    # contra un doble clic o un reintento por internet lento: si el mismo
    # intento llega dos veces, solo se registra un recibo.
    idempotency_key = models.CharField(
        max_length=64, unique=True, null=True, blank=True,
        help_text="Identificador único del intento de abono (protección anti doble envío)."
    )

    ORIGENES = (
        ('POS_VENTA', 'Pago en Punto de Venta (al facturar)'),
        ('ABONO_MASIVO', 'Abono Masivo desde módulo Clientes'),
        ('ABONO_CXC', 'Abono directo a CxC'),
        ('RUTA_MERCADO', 'Cobranza en Ruta de Mercado'),
    )
    origen = models.CharField(max_length=20, choices=ORIGENES, default='ABONO_MASIVO')
    
    venta_origen = models.ForeignKey(Venta, on_delete=models.SET_NULL, null=True, blank=True, related_name='recibos')
    # >>> FASE 1A: sesión de caja en la que se recibió el dinero <<<
    sesion_caja = models.ForeignKey(
        SesionCaja, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='recibos',
        help_text="Sesión de caja en la que se recibió este pago (null si fue por admin/offline)"
    )
    
    class Meta:
        ordering = ['-fecha']
        verbose_name = "Recibo de Abono"
        verbose_name_plural = "Recibos de Abono"
    
    def __str__(self):
        return f"Recibo #{self.id} - {self.cliente.nombre} - ${self.monto_total_entregado:.2f}"

    @classmethod
    def crear_desde_abonos(cls, cliente, usuario, tasa_cambio, monto_total, 
                           desglose_metodos, origen, abonos_list, venta_origen=None, 
                           sobrante=Decimal('0.00'), referencia='', sesion_caja=None,
                           fecha=None, idempotency_key=None):
        """
        Crea un ReciboAbono + sus aplicaciones a partir de una lista de abonos ya ejecutados.
        Cada item de abonos_list debe ser: {
            'cxc': cuenta_por_cobrar_obj,
            'monto_aplicado': Decimal,
            'saldo_antes': Decimal,
            'saldo_despues': Decimal,
            'origen_dinero': 'EFECTIVO' | 'SALDO_FAVOR'
        }
        FASE 1B: sesion_caja vincula el recibo al turno donde se recibió el dinero.
        Retorna el ReciboAbono creado.
        """
        with transaction.atomic():
            recibo = cls.objects.create(
                cliente=cliente,
                usuario=usuario,
                fecha=fecha or timezone.now(),
                monto_total_entregado=monto_total,
                desglose_metodos=desglose_metodos,
                tasa_cambio=tasa_cambio,
                sobrante_a_favor=sobrante,
                referencia=referencia,
                idempotency_key=idempotency_key,
                origen=origen,
                venta_origen=venta_origen,
                sesion_caja=sesion_caja
            )

            for ab in abonos_list:
                ReciboAbonoAplicacion.objects.create(
                    recibo=recibo,
                    cuenta=ab['cxc'],
                    monto_aplicado=ab['monto_aplicado'],
                    saldo_antes=ab['saldo_antes'],
                    saldo_despues=ab['saldo_despues'],
                    saldo_la_factura=(ab['saldo_despues'] <= Decimal('0.00')),
                    origen_dinero=ab.get('origen_dinero', 'EFECTIVO')
                )

            return recibo
    
    @property
    def total_aplicado(self):
        return sum(app.monto_aplicado for app in self.aplicaciones.all())
    
    @property
    def facturas_afectadas_count(self):
        return self.aplicaciones.count()


# ==============================================================================
# 7. CIERRE DE CAJA (FASE 1A) — Fotografía inmutable del cierre de una sesión
# ==============================================================================

class CierreCaja(models.Model):
    """
    Foto inmutable del cierre de una sesión de caja.

    Una vez creado, NUNCA se recalcula: cambiar SesionCaja no debe alterar un
    cierre histórico. Los detalles por método van en CierrePorMetodoPago y el
    desglose completo (ventas, abonos, egresos, vueltos) en snapshot_json.

    Convención de moneda: _principal = USD, _secundaria = BS (igual que el resto
    del código). Los importes "principal" de totales de turno están valorizados
    a la tasa histórica de cada transacción.
    """
    sesion = models.OneToOneField(SesionCaja, on_delete=models.CASCADE, related_name='cierre')
    fecha_cierre = models.DateTimeField(auto_now_add=True)
    usuario_cierre = models.ForeignKey(Usuario, on_delete=models.RESTRICT)

    # --- Totales del turno (USD valorizado a tasa histórica) ---
    total_facturado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Contado + crédito emitido en el turno")
    total_cobrado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Dinero realmente recibido (pagos de ventas + abonos CxC del turno), sin doble conteo")
    total_credito_generado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="CxC nuevas generadas en el turno")
    total_abonos_cxc_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Abonos a CxC viejas recibidos en el turno")

    # --- Caja física (gaveta) ---
    fondo_inicial_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    fondo_inicial_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    efectivo_esperado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    efectivo_esperado_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    efectivo_declarado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    efectivo_declarado_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    descuadre_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Declarado USD - Esperado USD")
    descuadre_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Declarado BS - Esperado BS")
    descuadre_total_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Descuadre consolidado en USD (incluye BS / tasa_cierre)")

    # --- Vueltos del turno (Anexo A) ---
    vuelto_entregado_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vuelto_entregado_secundaria = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    vuelto_retenido_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'),
        help_text="Vuelto aplicado a CxC + guardado como saldo a favor (no salió de la gaveta)")

    # --- Contexto cambiario ---
    tasa_apertura = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('1.00'))
    tasa_cierre = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('1.00'))
    diferencia_cambiaria_estimada_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # --- Snapshot completo (auditoría forense / reconstruir reporte) ---
    snapshot_json = models.JSONField(default=dict)

    observacion = models.TextField(blank=True)
    firma_cajero = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ['-fecha_cierre']
        verbose_name = "Cierre de Caja"
        verbose_name_plural = "Cierres de Caja"

    def __str__(self):
        return f"Cierre Sesión #{self.sesion_id} - {self.fecha_cierre}"

    @property
    def requiere_revision(self):
        """True si hay algún descuadre fuera de tolerancia (±$0.01 / ±Bs 1)."""
        if (
            abs(self.descuadre_principal) > Decimal('0.01')
            or abs(self.descuadre_secundaria) > Decimal('1.00')
        ):
            return True
        # El desglose por método también debe cuadrar: antes solo se miraba el
        # encabezado y un reparto mal hecho (+85 USD) quedaba marcado como OK.
        for fila in self.por_metodo.all():
            tolerancia = Decimal('1.00') if fila.moneda == 'SECUNDARIA' else Decimal('0.01')
            if abs(fila.descuadre_en_moneda) > tolerancia:
                return True
        return False


class CierrePorMetodoPago(models.Model):
    """
    Una fila por cada método de pago usado (o esperado) en el turno.
    Permite comparar efectivo USD vs Pago Móvil vs Zelle, etc., por separado.
    """
    cierre = models.ForeignKey(CierreCaja, on_delete=models.CASCADE, related_name='por_metodo')
    metodo = models.ForeignKey(MetodoPago, on_delete=models.RESTRICT)
    moneda = models.CharField(max_length=15, choices=MetodoPago.MONEDAS)

    # Cuánto debió recibir por este método
    esperado_en_moneda = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    esperado_equivalente_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    # Cuánto declaró el cajero (solo aplica a efectivo; se guarda para todos)
    declarado_en_moneda = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    declarado_equivalente_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    descuadre_en_moneda = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    descuadre_equivalente_principal = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    observacion = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ['metodo__moneda_referencia', 'metodo__nombre']
        unique_together = ('cierre', 'metodo')
        verbose_name = "Cierre por Método de Pago"
        verbose_name_plural = "Cierres por Método de Pago"

    def __str__(self):
        return f"Cierre #{self.cierre_id} - {self.metodo.nombre}: esperado {self.esperado_en_moneda} / declarado {self.declarado_en_moneda}"


class ReciboAbonoAplicacion(models.Model):
    """
    Cada línea de distribución: este recibo abonó X monto a Y factura/CxC.
    """
    recibo = models.ForeignKey(ReciboAbono, on_delete=models.CASCADE, related_name='aplicaciones')
    cuenta = models.ForeignKey(CuentaPorCobrar, on_delete=models.RESTRICT, related_name='aplicaciones_recibo')
    
    monto_aplicado = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_antes = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_despues = models.DecimalField(max_digits=15, decimal_places=2)
    saldo_la_factura = models.BooleanField(default=False)
    
    origen_dinero = models.CharField(
        max_length=20,
        choices=(('EFECTIVO', 'Dinero físico entregado'), ('SALDO_FAVOR', 'Saldo a favor del cliente')),
        default='EFECTIVO'
    )
    
    class Meta:
        verbose_name = "Aplicación de Recibo"
        verbose_name_plural = "Aplicaciones de Recibo"
        unique_together = ('recibo', 'cuenta')
    
    def __str__(self):
        estado = "SALDADA" if self.saldo_la_factura else "PARCIAL"
        return f"Recibo #{self.recibo.id} → CxC #{self.cuenta.id}: ${self.monto_aplicado:.2f} ({estado})"
