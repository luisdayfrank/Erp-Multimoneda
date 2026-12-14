import random
import logging
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.utils import get_column_letter
from django.http import HttpResponse
import io
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework.permissions import IsAuthenticated
from django.db import transaction
from django.db.models import Sum, Count, Q, DecimalField
from django.utils import timezone
from django.db.models.functions import Coalesce
from datetime import timedelta, datetime, time
from .models import (
    ConfiguracionGlobal, BorradorFactura,
    PresentacionProducto, Venta, Compra, CuentaPorCobrar, 
    CuentaPorPagar, InventarioAlmacen, SesionCaja, Cliente,
    MetodoPago, PagoCuentaCobrar, DetalleVenta, DetalleCompra,
    Producto, Proveedor, PagoCuentaPagar, ConceptoEgreso, DetalleEgresoInventario,
    Almacen,
    RutaMercado,
    RutaMercadoDetalle,
    RutaMercadoCredito,
    RutaMercadoPago,
    RutaMercadoGasto,
    TomaFisica, DetalleTomaFisica, AjusteInventario, DetalleAjusteInventario,
    InventarioAlmacen, Almacen, ConfiguracionGlobal, Producto, ReciboAbono,
    CierreCaja, TasaCambioDiaria
)
from .serializers import (
    PresentacionProductoSerializer, VentaSerializer, CompraSerializer, 
    SesionCajaSerializer, PagoCuentaCobrarSerializer, ClienteSerializer, 
    MetodoPagoSerializer, PagoCuentaPagarSerializer, ProveedorSerializer,
    ConceptoEgresoSerializer, EgresoCajaSerializer, EgresoInventarioSerializer,
    BorradorFacturaSerializer, AbonoMasivoSerializer,
    ReciboAbonoDetalleSerializer,
    RutaMercadoSerializer,
    ImportarExcelRutaSerializer,
    TomaFisicaListSerializer, TomaFisicaDetalleSerializer, CrearTomaFisicaSerializer,
    ActualizarConteoSerializer, AjusteInventarioSerializer,
    CierreCajaSerializer
)
from . import cierre_service
from .services.tasas import ProveedorTasaBCV  # FASE 1.6
from .permissions import IsCajeroOrSuperior, IsGerenteOrAdmin
from decimal import Decimal


# P16: logging en lugar de print() (evita UnicodeEncodeError con emojis en
# consolas cp1252 y no escribe diagnósticos en la salida estándar).
logger = logging.getLogger(__name__)


# ==============================================================================
# HELPERS DE FECHAS Y ORIGEN DE DOCUMENTOS
# ==============================================================================
def _fecha_doc(fecha):
    """
    Convierte una fecha (date) en datetime consciente para que el frontend
    reciba ISO completo y no pierda un día al parsear 'YYYY-MM-DD' como UTC.
    Si no hay fecha devuelve None: NUNCA se usa timezone.now() como fallback
    de un registro histórico (eso "movía" las fechas cada vez que se abría la ficha).
    """
    if not fecha:
        return None
    return timezone.make_aware(datetime.combine(fecha, time.min))


def _fecha_abono_dt(fecha):
    """
    Convierte la fecha (date) de un abono en datetime consciente al mediodía
    local. Así un abono registrado con fecha manual no se corre de día por UTC.
    Si no se recibe fecha, devuelve None para que el modelo use timezone.now().
    """
    if not fecha:
        return None
    if isinstance(fecha, datetime):
        if timezone.is_naive(fecha):
            return timezone.make_aware(fecha)
        return fecha
    return timezone.make_aware(datetime.combine(fecha, time(hour=12)))


def _tipo_documento_cxc(cxc):
    """
    Origen real de una CxC:
    - VENTA: tiene venta asociada
    - DEUDA_INICIAL: deuda migrada del cliente (flag es_deuda_inicial o legacy sin venta ni ruta)
    - CREDITO_RUTA: crédito generado al cerrar una Ruta de Mercado
    """
    if cxc.venta_id:
        return "VENTA"
    if cxc.es_deuda_inicial or not cxc.origen_ruta.exists():
        return "DEUDA_INICIAL"
    return "CREDITO_RUTA"


# ==============================================================================
# MEJORAS INVENTARIO — Desglose de stock por presentación (greedy)
# ==============================================================================
def desglosar_stock(producto, stock_base):
    """
    Convierte N unidades base en el desglose óptimo por presentación.
    Algoritmo greedy: de mayor factor_conversion a menor.

    Ej: stock 107 con [Bulto x10, Unidad x1]  -> 10 bultos + 7 unidades
        stock 107 con [Bulto x10, Medio x5, Unidad x1]
                                      -> 10 bultos + 1 medio bulto + 2 unidades

    Devuelve {'desglose': [...], 'residuo_unidades': float, 'total_unidades_base': float}.
    NOTA: si el stock es negativo (permitido por config) el desglose queda vacío.
    """
    presentaciones = list(
        PresentacionProducto.objects
        .filter(producto=producto)
        .select_related('unidad_medida')
        .order_by('-factor_conversion')
    )

    # Garantizar que la unidad base (factor 1) exista en el desglose
    factores_presentes = {p.factor_conversion for p in presentaciones}
    if Decimal('1.0000') not in factores_presentes:
        presentaciones.append(None)  # None = unidad base del producto

    restante = Decimal(str(stock_base))
    desglose = []

    for pres in presentaciones:
        if pres is None:
            factor = Decimal('1.0000')
            nombre = producto.unidad_medida.nombre if producto.unidad_medida else 'Unidad'
            sigla = producto.unidad_medida.sigla if producto.unidad_medida else 'und'
            pres_id = None
        else:
            factor = Decimal(str(pres.factor_conversion))
            nombre = pres.unidad_medida.nombre if pres.unidad_medida else f"x{factor}"
            sigla = pres.unidad_medida.sigla if pres.unidad_medida else 'und'
            pres_id = pres.id

        if factor <= 0:
            continue

        cantidad = int(restante // factor)
        if cantidad > 0:
            desglose.append({
                'presentacion_id': pres_id,
                'nombre': nombre,
                'sigla': sigla,
                'factor': float(factor),
                'cantidad': cantidad,
                'unidades_base': float(cantidad * factor),
            })
            restante -= cantidad * factor

    return {
        'desglose': desglose,
        'residuo_unidades': float(restante),
        'total_unidades_base': float(stock_base),
    }


class GestionCajaAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        sesion = SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').first()
        if sesion:
            serializer = SesionCajaSerializer(sesion)
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response({"mensaje": "No hay caja abierta."}, status=status.HTTP_404_NOT_FOUND)

    def post(self, request):
        if SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').exists():
            return Response({"error": "Ya tienes un turno de caja abierto."}, status=status.HTTP_400_BAD_REQUEST)

        serializer = SesionCajaSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(usuario=request.user, estado='ABIERTA')
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        # Cierre legacy: un único camino atómico. La sesión NO se marca CERRADA
        # hasta que el snapshot (CierreCaja) se crea correctamente. Si algo falla,
        # se hace rollback y el turno sigue abierto.
        try:
            declarado_p = Decimal(str(request.data.get('reporte_cierre_principal', '0') or '0'))
            declarado_s = Decimal(str(request.data.get('reporte_cierre_secundaria', '0') or '0'))
        except Exception:
            return Response(
                {"error": "Los montos de cierre deben ser numéricos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                sesion = (
                    SesionCaja.objects.select_for_update()
                    .filter(usuario=request.user, estado='ABIERTA')
                    .first()
                )
                if not sesion:
                    return Response(
                        {"error": "No tienes ninguna caja abierta para cerrar."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                cierre_service.crear_cierre(
                    sesion, request.user,
                    declarado_efectivo_principal=declarado_p,
                    declarado_efectivo_secundaria=declarado_s,
                    observacion='Cierre registrado por el flujo legacy (PUT /pos/caja/).',
                )
                sesion.refresh_from_db()
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Error al cerrar caja por el flujo legacy")
            return Response(
                {"error": "No se pudo registrar el cierre. El turno sigue abierto."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(SesionCajaSerializer(sesion).data, status=status.HTTP_200_OK)


class CatalogoPosAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        sesion = SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').first()

        if not sesion:
            return Response(
                {"mensaje": "No hay caja abierta válida para operar."}, 
                status=status.HTTP_400_BAD_REQUEST
            )

        hoy = timezone.localtime().date()
        fecha_apertura_dia = timezone.localtime(sesion.fecha_apertura).date()

        if fecha_apertura_dia < hoy:
            return Response(
                {"mensaje": "Caja de un día anterior. Cierre obligatorio."}, 
                status=status.HTTP_400_BAD_REQUEST
            )

        logger.debug("Catalogo solicitado por: %s (caja OK)", request.user.username)

        presentaciones = PresentacionProducto.objects.all()
        serializer = PresentacionProductoSerializer(presentaciones, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ProcesarVentaAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    # FIX VENTAS-1 (integridad transaccional):
    # ANTES el @transaction.atomic envolvía el try/except: si procesar_venta()
    # fallaba (stock, límite de crédito...) la excepción se convertía en una
    # respuesta HTTP "normal" y el COMMIT dejaba una Venta BORRADOR huérfana en
    # la BD. Ese registro podía procesarse después a mano en el admin y sumar
    # DOS veces la misma operación en el dashboard.
    # AHORA el try/except queda FUERA del bloque atómico: cualquier fallo hace
    # rollback real y no queda ningún registro.
    def post(self, request):
        serializer = VentaSerializer(data=request.data, context={'request': request})

        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                venta = serializer.save()
                resultado_proceso = venta.procesar_venta()
        except ValueError as e:
            # Incluye el guard anti-duplicado de VentaSerializer.create
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            # Los errores de validación del serializer (caja cerrada, turno de
            # ayer, etc.) también deben llegar claros al cajero, no como un 500.
            detail = getattr(e, 'detail', None)
            if detail is not None:
                return Response({"error": str(detail)}, status=status.HTTP_400_BAD_REQUEST)
            return Response({"error": "Error interno al procesar la transacción."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Recargar cliente para obtener saldo a favor actualizado
        cliente = venta.cliente
        cliente.refresh_from_db()

        return Response({
            "mensaje": "Venta procesada exitosamente",
            "venta_id": venta.id,
            "cajero": request.user.username,
            "total_cobrado": venta.total_principal,
            "tipo": venta.tipo,
            "saldo_favor_usado": float(resultado_proceso['saldo_favor_usado']),
            "sobrante_abono": float(resultado_proceso['sobrante_abono']),
            "saldo_restante_cxc": float(resultado_proceso['saldo_restante']),
            "estado_cxc": resultado_proceso['estado_cxc'],
            "saldo_favor_cliente": float(cliente.saldo_a_favor),
            "saldo_favor_a_nueva": float(resultado_proceso.get('saldo_favor_a_nueva', Decimal('0'))),
            # >>> FASE 1.5: vuelto registrado y distribuido <<<
            "vuelto_total_principal": float(venta.vuelto_total_principal),
            "vuelto_entregado_principal": float(venta.vuelto_entregado_principal),
            "vuelto_entregado_secundaria": float(venta.vuelto_entregado_secundaria),
            "vuelto_aplicado_cxc_principal": float(venta.vuelto_aplicado_cxc_principal),
            "vuelto_a_saldo_favor_principal": float(venta.vuelto_a_saldo_favor_principal),
            "vuelto_distribuido": bool(resultado_proceso.get('vuelto_distribuido', False)),
            "abonos_cxc_viejas": [
                {
                    "cxc_id": a['cxc_id'],
                    "venta_id": a['venta_id'],
                    "monto_aplicado": float(a['monto_aplicado']),
                    "saldo_restante": float(a['saldo_restante']),
                    "estado": a['estado'],
                    "origen": a.get('origen', 'EFECTIVO')
                } for a in resultado_proceso.get('abonos_cxc_viejas', [])
            ],
            "abono_nueva_cxc": float(resultado_proceso.get('abono_nueva_cxc', 0)),
            "deuda_total_cliente": float(resultado_proceso.get('deuda_total_cliente', Decimal('0'))),
        }, status=status.HTTP_201_CREATED)


class ProcesarCompraAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    # FIX VENTAS-1: mismo arreglo que en ProcesarVentaAPIView. Si procesar_compra()
    # falla, no debe quedar una Compra BORRADOR huérfana en la BD.
    def post(self, request):
        serializer = CompraSerializer(data=request.data, context={'request': request})

        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                compra = serializer.save()
                compra.procesar_compra()
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            detail = getattr(e, 'detail', None)
            if detail is not None:
                return Response({"error": str(detail)}, status=status.HTTP_400_BAD_REQUEST)
            return Response({"error": "Error interno al procesar la compra."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({
            "mensaje": "Compra registrada y stock actualizado exitosamente",
            "compra_id": compra.id,
            "registrado_por": request.user.username,
            "total_pagar": compra.total_principal
        }, status=status.HTTP_201_CREATED)


class RegistrarAbonoMasivoAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def post(self, request):
        serializer = AbonoMasivoSerializer(data=request.data, context={'request': request})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        cliente_id = serializer.validated_data['cliente_id']
        pagos_data = serializer.validated_data['pagos']
        tasa_cambio = serializer.validated_data.get('tasa_cambio') or Decimal('0.00')
        guardar_saldo_favor = serializer.validated_data.get('guardar_saldo_favor', False)
        fecha_dia = serializer.validated_data.get('fecha')
        fecha_dt = _fecha_abono_dt(fecha_dia) or timezone.now()
        referencia = (serializer.validated_data.get('referencia') or '').strip()
        idempotency_key = (serializer.validated_data.get('idempotency_key') or '').strip() or None

        # CORRECCIÓN: Definir tolerancia global para toda la operación
        TOLERANCIA = Decimal('0.01')

        try:
            # Bloquea al cliente mientras se distribuye el abono.
            cliente = Cliente.objects.select_for_update().get(pk=cliente_id)
        except Cliente.DoesNotExist:
            return Response({"error": "Cliente no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        # Idempotencia: si este mismo intento ya se registró (doble clic o
        # reintento por internet lento), devolvemos el resultado sin volver a
        # descontar deuda ni crear otro recibo. select_for_update garantiza que
        # un segundo envío concurrente espere y vea el recibo ya confirmado.
        if idempotency_key:
            recibo_existente = ReciboAbono.objects.select_for_update().filter(
                cliente=cliente,
                idempotency_key=idempotency_key
            ).first()
            if recibo_existente:
                return Response({
                    "mensaje": "Este abono ya había sido registrado. No se duplicó.",
                    "duplicado": True,
                    "recibo_id": recibo_existente.id,
                    "total_abono": float(recibo_existente.monto_total_entregado),
                    "facturas_afectadas": [],
                    "saldo_a_favor": float(cliente.saldo_a_favor),
                    "saldo_sobrante_guardado": float(recibo_existente.sobrante_a_favor),
                }, status=status.HTTP_200_OK)

        # Resolver métodos en lote (antes: una consulta por cada pago).
        # Nota: el serializer entrega los valores del DictField como texto, así
        # que metodo_id debe normalizarse a entero antes de usarlo como clave.
        def _metodo_id(valor):
            try:
                return int(valor)
            except (TypeError, ValueError):
                return None

        ids_metodos = [
            mid for mid in (_metodo_id(p.get('metodo_id')) for p in pagos_data)
            if mid is not None
        ]
        metodos_map = {m.id: m for m in MetodoPago.objects.filter(id__in=ids_metodos)}
        metodos_usados = []

        # Calcular total del abono en USD. Toda validación ocurre ANTES de
        # escribir: un 400 ya no puede dejar pagos o saldos a medio aplicar.
        total_abono_usd = Decimal('0.00')
        desglose_metodos = []
        for pago in pagos_data:
            metodo = metodos_map.get(_metodo_id(pago.get('metodo_id')))
            if not metodo:
                return Response(
                    {"error": f"Método de pago inválido: {pago.get('metodo_id')}."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            monto = Decimal(str(pago['monto_pagado']))
            if monto <= Decimal('0.00'):
                return Response(
                    {"error": "Cada línea de pago debe tener un monto mayor a cero."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if metodo.moneda_referencia == 'SECUNDARIA' and tasa_cambio <= 0:
                return Response(
                    {"error": "Debes indicar una tasa de cambio mayor a cero para pagos en bolívares."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if metodo.moneda_referencia == 'SECUNDARIA':
                monto_usd = (monto / tasa_cambio).quantize(Decimal('0.01'))
            else:
                monto_usd = monto
            total_abono_usd += monto_usd
            metodos_usados.append(metodo)

            desglose_metodos.append({
                'metodo_id': metodo.id,
                'metodo_nombre': metodo.nombre,
                'moneda': metodo.moneda_referencia,
                'monto_pagado': float(monto),
                'monto_equivalente_usd': float(monto_usd),
                'referencia': str(pago.get('referencia') or referencia or '')
            })

        if total_abono_usd <= Decimal('0.00'):
            return Response(
                {"error": "El total del abono debe ser mayor a cero."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # FASE 1B: sesión abierta del cajero (null = offline, no suma al arqueo).
        # Un abono con fecha pasada no pertenece al turno abierto de hoy.
        sesion = SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').first()
        if fecha_dia is not None and fecha_dia < timezone.localdate():
            sesion = None

        facturas_pendientes = list(
            CuentaPorCobrar.objects.select_for_update().filter(
                cliente=cliente,
                estado__in=['PENDIENTE', 'VENCIDA']
            ).select_related('venta').order_by('fecha_creacion', 'id')  # FIFO por antigüedad
        )

        saldo_favor_disponible = cliente.saldo_a_favor or Decimal('0.00')
        total_deuda = sum((c.saldo_pendiente for c in facturas_pendientes), Decimal('0.00'))
        # El saldo a favor cubre deuda antes de aplicar el dinero nuevo.
        deuda_neta = max(total_deuda - saldo_favor_disponible, Decimal('0.00'))
        sobrante_previsto = total_abono_usd - deuda_neta

        # Validar ANTES de escribir. Si el abono excede la deuda y no se
        # autorizó guardar saldo a favor, se devuelve 400 sin efectos.
        if sobrante_previsto > TOLERANCIA and not guardar_saldo_favor:
            return Response({
                "error": "El monto del abono supera la deuda total del cliente.",
                "requiere_confirmacion_saldo": True,
                "monto_sobrante": float(sobrante_previsto),
            }, status=status.HTTP_400_BAD_REQUEST)

        # Caso: no hay facturas pendientes y el cliente quiere guardar saldo a favor.
        if not facturas_pendientes:
            cliente.saldo_a_favor += total_abono_usd
            cliente.save(update_fields=['saldo_a_favor'])

            ReciboAbono.objects.create(
                cliente=cliente,
                usuario=request.user,
                fecha=fecha_dt,
                monto_total_entregado=total_abono_usd,
                desglose_metodos=desglose_metodos,
                tasa_cambio=tasa_cambio,
                sobrante_a_favor=total_abono_usd,
                origen='ABONO_MASIVO',
                sesion_caja=sesion,
                referencia=referencia or "Saldo a favor - Cliente sin facturas pendientes",
                idempotency_key=idempotency_key
            )

            return Response({
                "mensaje": "Saldo a favor guardado exitosamente.",
                "saldo_a_favor_total": float(cliente.saldo_a_favor),
                "saldo_a_favor": float(cliente.saldo_a_favor),
                "monto_guardado": float(total_abono_usd)
            }, status=status.HTTP_200_OK)

        # Guardar saldo_antes de cada cuenta para el recibo y el reporte.
        saldo_antes_por_cxc = {c.id: c.saldo_pendiente for c in facturas_pendientes}
        efectivo_por_cxc = {}

        # 1) Aplicar el saldo a favor existente (FIFO) antes del dinero nuevo.
        saldo_favor_usado = Decimal('0.00')
        for cxc in facturas_pendientes:
            if saldo_favor_disponible <= TOLERANCIA:
                break

            aplicar = min(saldo_favor_disponible, cxc.saldo_pendiente)
            if aplicar <= Decimal('0.00'):
                continue

            PagoCuentaCobrar.objects.create(
                cuenta=cxc,
                usuario=request.user,
                fecha=fecha_dt,
                monto_abono_principal=aplicar,
                monto_entregado_secundaria=Decimal('0.00'),
                tasa_cambio_pago=tasa_cambio or Decimal('1.00'),
                metodo=None,
                sesion_caja=None,
                origen='SALDO_FAVOR',
                referencia='Saldo a favor aplicado automáticamente'
            )

            cxc.saldo_pendiente -= aplicar
            if cxc.saldo_pendiente <= TOLERANCIA:
                cxc.saldo_pendiente = Decimal('0.00')
                cxc.estado = 'PAGADA'
            cxc.save(update_fields=['saldo_pendiente', 'estado'])

            saldo_favor_disponible -= aplicar
            cliente.saldo_a_favor -= aplicar
            saldo_favor_usado += aplicar

        if saldo_favor_usado > Decimal('0.00'):
            cliente.save(update_fields=['saldo_a_favor'])

        # 2) Distribuir el dinero nuevo FIFO.
        abono_restante = total_abono_usd
        for cxc in facturas_pendientes:
            if abono_restante <= TOLERANCIA:
                break
            if cxc.saldo_pendiente <= Decimal('0.00'):
                continue

            monto_aplicar = min(abono_restante, cxc.saldo_pendiente)

            PagoCuentaCobrar.objects.create(
                cuenta=cxc,
                usuario=request.user,
                fecha=fecha_dt,
                monto_abono_principal=monto_aplicar,
                monto_entregado_secundaria=Decimal('0.00'),
                tasa_cambio_pago=tasa_cambio,
                # FASE 1B: método (si fue un solo método), sesión y origen
                metodo=(metodos_usados[0] if len(metodos_usados) == 1 else None),
                sesion_caja=sesion,
                origen='ABONO_MASIVO',
                referencia="Abono distribuido automáticamente"
            )

            cxc.saldo_pendiente -= monto_aplicar
            if cxc.saldo_pendiente <= TOLERANCIA:
                cxc.saldo_pendiente = Decimal('0.00')
                cxc.estado = 'PAGADA'
            cxc.save(update_fields=['saldo_pendiente', 'estado'])

            abono_restante -= monto_aplicar
            efectivo_por_cxc[cxc.id] = monto_aplicar

        # 3) Excedente del dinero nuevo → saldo a favor (ya autorizado arriba).
        saldo_sobrante = Decimal('0.00')
        if abono_restante > TOLERANCIA:
            abono_restante = abono_restante.quantize(Decimal('0.01'))
            cliente.saldo_a_favor += abono_restante
            cliente.save(update_fields=['saldo_a_favor'])
            saldo_sobrante = abono_restante
        elif abono_restante > Decimal('0.00'):
            abono_restante = Decimal('0.00')

        # 4) Reporte de facturas afectadas (incluye las pagadas con saldo a favor).
        facturas_pagadas = []
        aplicaciones = []
        for cxc in facturas_pendientes:
            saldo_antes = saldo_antes_por_cxc.get(cxc.id, Decimal('0.00'))
            total_aplicado = saldo_antes - cxc.saldo_pendiente
            if total_aplicado <= Decimal('0.00'):
                continue

            facturas_pagadas.append({
                "cxc_id": cxc.id,
                "venta_id": cxc.venta.id if cxc.venta else None,
                "monto_aplicado": float(total_aplicado),
                "saldo_restante": float(cxc.saldo_pendiente),
                "estado": cxc.estado
            })

            aplicaciones.append({
                'cxc': cxc,
                'monto_aplicado': total_aplicado,
                'saldo_antes': saldo_antes,
                'saldo_despues': cxc.saldo_pendiente,
                'origen_dinero': (
                    'EFECTIVO' if efectivo_por_cxc.get(cxc.id, Decimal('0.00')) > Decimal('0.00')
                    else 'SALDO_FAVOR'
                )
            })

        if aplicaciones:
            ReciboAbono.crear_desde_abonos(
                cliente=cliente,
                usuario=request.user,
                fecha=fecha_dt,
                tasa_cambio=tasa_cambio,
                monto_total=total_abono_usd,
                desglose_metodos=desglose_metodos,
                origen='ABONO_MASIVO',
                abonos_list=aplicaciones,
                sobrante=saldo_sobrante,
                sesion_caja=sesion,
                referencia=referencia or f"Abono masivo - {len(facturas_pagadas)} facturas afectadas",
                idempotency_key=idempotency_key
            )
        elif saldo_sobrante > Decimal('0.00'):
            # Caso borde: no hubo facturas que aplicar, pero el dinero quedó
            # como saldo a favor. Se registra el recibo para dejar rastro y
            # persistir la clave de idempotencia.
            ReciboAbono.objects.create(
                cliente=cliente,
                usuario=request.user,
                fecha=fecha_dt,
                monto_total_entregado=total_abono_usd,
                desglose_metodos=desglose_metodos,
                tasa_cambio=tasa_cambio,
                sobrante_a_favor=saldo_sobrante,
                origen='ABONO_MASIVO',
                sesion_caja=sesion,
                referencia=referencia or "Abono a saldo a favor",
                idempotency_key=idempotency_key
            )

        return Response({
            "mensaje": "Abono procesado exitosamente.",
            "total_abono": float(total_abono_usd),
            "saldo_favor_usado": float(saldo_favor_usado),
            "facturas_afectadas": facturas_pagadas,
            "saldo_a_favor": float(cliente.saldo_a_favor),
            "saldo_sobrante_guardado": float(saldo_sobrante)
        }, status=status.HTTP_201_CREATED)


class RegistrarAbonoCxCAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    @transaction.atomic
    def post(self, request):
        serializer = PagoCuentaCobrarSerializer(data=request.data, context={'request': request})

        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Bloque interno: si procesar_pago o el recibo fallan, se revierte
            # TODO (antes quedaba el PagoCuentaCobrar creado y se devolvía 400).
            with transaction.atomic():
                pago = serializer.save()
                pago.procesar_pago()

                fecha_dia = (
                    timezone.localtime(pago.fecha).date()
                    if pago.fecha else timezone.localdate()
                )
                fecha_dt = _fecha_abono_dt(fecha_dia)

                # FASE 1B: todo abono directo genera ReciboAbono vinculado a la
                # sesión abierta (antes había pagos sin recibo y sin turno).
                sesion = SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').first()
                # Un abono con fecha pasada no pertenece al turno abierto de hoy.
                if fecha_dia < timezone.localdate():
                    sesion = None

                if pago.metodo:
                    desglose = [{
                        'metodo_id': pago.metodo.id,
                        'metodo_nombre': pago.metodo.nombre,
                        'monto_pagado': float(
                            pago.monto_entregado_secundaria
                            if pago.metodo.moneda_referencia == 'SECUNDARIA'
                            else pago.monto_abono_principal
                        ),
                        'monto_equivalente_usd': float(pago.monto_abono_principal),
                        'referencia': pago.referencia or '',
                    }]
                else:
                    es_bs = pago.monto_entregado_secundaria > 0
                    desglose = [{
                        'metodo_id': None,
                        'moneda': 'SECUNDARIA' if es_bs else 'PRINCIPAL',
                        'monto_pagado': float(
                            pago.monto_entregado_secundaria if es_bs else pago.monto_abono_principal
                        ),
                        'monto_equivalente_usd': float(pago.monto_abono_principal),
                        'referencia': pago.referencia or '',
                    }]

                recibo = ReciboAbono.crear_desde_abonos(
                    cliente=pago.cuenta.cliente,
                    usuario=request.user,
                    fecha=fecha_dt,
                    tasa_cambio=pago.tasa_cambio_pago,
                    monto_total=pago.monto_abono_principal,
                    desglose_metodos=desglose,
                    origen='ABONO_CXC',
                    abonos_list=[{
                        'cxc': pago.cuenta,
                        'monto_aplicado': pago.monto_abono_principal,
                        'saldo_antes': pago.cuenta.saldo_pendiente + pago.monto_abono_principal,
                        'saldo_despues': pago.cuenta.saldo_pendiente,
                        'origen_dinero': 'EFECTIVO',
                    }],
                    sesion_caja=sesion,
                    referencia=pago.referencia or f"Abono directo a CxC #{pago.cuenta_id}",
                )

                respuesta = {
                    "mensaje": "Abono registrado exitosamente",
                    "pago_id": pago.id,
                    "recibo_id": recibo.id,
                    "nuevo_saldo_pendiente": pago.cuenta.saldo_pendiente,
                    "estado_cuenta": pago.cuenta.estado
                }

            return Response(respuesta, status=status.HTTP_201_CREATED)

        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            return Response({"error": "Error interno del servidor."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class DashboardResumenAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request):
        from datetime import datetime, time, timedelta
        from decimal import Decimal

        # timezone.localtime() respeta TIME_ZONE del .env automáticamente
        ahora = timezone.localtime()
        hoy = ahora.date()
        inicio_mes = hoy.replace(day=1)

        # Construimos rangos naive en Caracas y los convertimos a aware
        inicio_hoy = timezone.make_aware(datetime.combine(hoy, time.min))
        fin_hoy = timezone.make_aware(datetime.combine(hoy + timedelta(days=1), time.min))
        inicio_mes_dt = timezone.make_aware(datetime.combine(inicio_mes, time.min))

        # VENTAS POS (usamos __lt en lugar de __lte para evitar inclusión del límite)
        ventas_hoy_qs = Venta.objects.filter(
            fecha__gte=inicio_hoy, fecha__lt=fin_hoy, estado='PROCESADA'
        )
        ventas_hoy = ventas_hoy_qs.aggregate(
            total_usd=Sum('total_principal'),
            cantidad_facturas=Count('id')
        )

        ventas_mes_qs = Venta.objects.filter(
            fecha__gte=inicio_mes_dt, fecha__lt=fin_hoy, estado='PROCESADA'
        )
        ventas_mes = ventas_mes_qs.aggregate(total_usd=Sum('total_principal'))

        # RUTAS DE MERCADO
        rutas_hoy_qs = RutaMercado.objects.filter(
            fecha__gte=inicio_hoy, fecha__lt=fin_hoy, estado='CERRADA'
        )
        rutas_hoy = rutas_hoy_qs.aggregate(total_usd=Sum('total_venta_usd'))

        rutas_mes_qs = RutaMercado.objects.filter(
            fecha__gte=inicio_mes_dt, fecha__lt=fin_hoy, estado='CERRADA'
        )
        rutas_mes = rutas_mes_qs.aggregate(total_usd=Sum('total_venta_usd'))

        # FIX DASHBOARD-1: se guarda el desglose POS vs Rutas para poder ver de
        # dónde sale cada dólar del KPI (una venta mensual "inflada" suele venir
        # de una de estas dos fuentes, nunca de la consulta SQL en sí).
        hoy_pos_usd = ventas_hoy['total_usd'] or Decimal('0.00')
        hoy_rutas_usd = rutas_hoy['total_usd'] or Decimal('0.00')
        mes_pos_usd = ventas_mes['total_usd'] or Decimal('0.00')
        mes_rutas_usd = rutas_mes['total_usd'] or Decimal('0.00')

        total_hoy_usd = hoy_pos_usd + hoy_rutas_usd
        total_mes_usd = mes_pos_usd + mes_rutas_usd

        # FIX DASHBOARD-2: separar COBRADO vs FIADO de lo vendido este mes.
        # El KPI es ingreso BRUTO: cuenta el fiado completo aunque el dinero no
        # haya entrado. Con estas dos líneas la tarjeta se explica sola:
        #   Acumulado (bruto) = Cobrado + Fiado pendiente
        # (incluye el fiado de las rutas de mercado, que son CxC sin venta).
        fiado_pos = CuentaPorCobrar.objects.filter(
            venta__in=ventas_mes_qs
        ).aggregate(t=Sum('saldo_pendiente'))['t'] or Decimal('0.00')

        fiado_rutas = CuentaPorCobrar.objects.filter(
            origen_ruta__ruta__in=rutas_mes_qs
        ).aggregate(t=Sum('saldo_pendiente'))['t'] or Decimal('0.00')

        mes_fiado_pendiente = fiado_pos + fiado_rutas
        mes_cobrado = total_mes_usd - mes_fiado_pendiente

        # CXC / CXP / STOCK (sin cambios)
        cxc_pendientes = CuentaPorCobrar.objects.filter(
            estado__in=['PENDIENTE', 'VENCIDA']
        ).aggregate(
            total_deuda=Sum('saldo_pendiente'),
            clientes_deudores=Count('cliente', distinct=True)
        )

        cxp_pendientes = CuentaPorPagar.objects.filter(
            estado__in=['PENDIENTE', 'VENCIDA']
        ).aggregate(total_deuda=Sum('saldo_pendiente'))

        inventario_critico = InventarioAlmacen.objects.filter(
            stock_actual_unidades_base__lte=10
        ).select_related('producto', 'almacen').order_by('stock_actual_unidades_base')[:5]

        lista_alertas_stock = [
            {
                "producto": item.producto.nombre,
                "almacen": item.almacen.nombre,
                "stock_actual": item.stock_actual_unidades_base,
                "unidad": item.producto.unidad_medida.sigla
            }
            for item in inventario_critico
        ]

        # >>> MEJORA INVENTARIO: capital inmovilizado (1 query agrupada + Decimal en
        # Python; evita overflow DECIMAL(15,4) x DECIMAL(15,4) en SQL) <<<
        inventario_filas = InventarioAlmacen.objects.filter(
            almacen__activo=True
        ).values(
            'producto_id', 'producto__costo_base_moneda_principal'
        ).annotate(stock=Sum('stock_actual_unidades_base'))

        inventario_valor_total = Decimal('0.00')
        productos_con_stock = 0
        for fila in inventario_filas:
            stock_fila = fila['stock'] or Decimal('0.00')
            if stock_fila > 0:
                productos_con_stock += 1
            inventario_valor_total += stock_fila * (
                fila['producto__costo_base_moneda_principal'] or Decimal('0.00')
            )

        return Response({
            "ventas": {
                "hoy_total": float(total_hoy_usd),
                "hoy_cantidad": ventas_hoy['cantidad_facturas'] or 0,
                "mes_total": float(total_mes_usd),
                # FIX DASHBOARD-1: desglose para diagnosticar ventas "infladas"
                "hoy_pos_usd": float(hoy_pos_usd),
                "hoy_rutas_usd": float(hoy_rutas_usd),
                "mes_pos_usd": float(mes_pos_usd),
                "mes_rutas_usd": float(mes_rutas_usd),
                # FIX DASHBOARD-2: bruto = cobrado + fiado pendiente
                "mes_fiado_pendiente": float(mes_fiado_pendiente),
                "mes_cobrado": float(mes_cobrado),
            },
            "finanzas": {
                "por_cobrar_total": cxc_pendientes['total_deuda'] or 0.00,
                "clientes_con_deuda": cxc_pendientes['clientes_deudores'] or 0,
                "por_pagar_total": cxp_pendientes['total_deuda'] or 0.00,
            },
            "alertas": {
                "inventario_bajo": lista_alertas_stock
            },
            # >>> MEJORA INVENTARIO: capital inmovilizado en inventario <<<
            "inventario": {
                "valor_total_usd": float(inventario_valor_total),
                "productos_con_stock": productos_con_stock,
            }
        }, status=status.HTTP_200_OK)

class DatosInicialesPOSAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        clientes = Cliente.objects.annotate(
            deuda_total=Coalesce(
                Sum('cuentaporcobrar__saldo_pendiente', filter=Q(cuentaporcobrar__estado__in=['PENDIENTE', 'VENCIDA'])),
                Decimal('0.00'),
                output_field=DecimalField()
            )
        ).order_by('nombre')
        metodos = MetodoPago.objects.filter(activo=True)

        return Response({
            "clientes": ClienteSerializer(clientes, many=True).data,
            "metodos_pago": MetodoPagoSerializer(metodos, many=True).data
        }, status=status.HTTP_200_OK)


class ClienteListCreateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        clientes = Cliente.objects.annotate(
            deuda_total=Coalesce(
                Sum('cuentaporcobrar__saldo_pendiente', filter=Q(cuentaporcobrar__estado__in=['PENDIENTE', 'VENCIDA'])),
                Decimal('0.00'),
                output_field=DecimalField()
            )
        ).order_by('nombre')

        data = []
        for c in clientes:
            data.append({
                "id": c.id,
                "nombre": c.nombre,
                "documento": c.documento,
                "telefono": c.telefono,
                "limite_credito": float(c.limite_credito),
                "deuda_total": float(c.deuda_total),
                "saldo_a_favor": float(c.saldo_a_favor),
                "deuda_inicial": float(c.deuda_inicial)
            })
        return Response(data, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = ClienteSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ClienteDetalleHistorialAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            cliente = Cliente.objects.get(pk=pk)
            ventas = Venta.objects.filter(cliente=cliente).order_by('-fecha')
            pagos = PagoCuentaCobrar.objects.filter(cuenta__cliente=cliente).select_related(
                'cuenta__venta', 'metodo', 'usuario'
            ).order_by('-fecha')

            cxc_pendientes = CuentaPorCobrar.objects.filter(cliente=cliente, estado__in=['PENDIENTE', 'VENCIDA'])

            config = ConfiguracionGlobal.objects.first()
            tasa_actual = float(config.tasa_cambio_actual) if config else 1.00

            data_cliente = ClienteSerializer(cliente).data
            deuda_total = cxc_pendientes.aggregate(total=Sum('saldo_pendiente'))['total'] or 0.00

            # ═══════════════════════════════════════════════════════
            # DOCUMENTOS: Ventas reales + Deudas iniciales unificados
            # ═══════════════════════════════════════════════════════
            documentos = []

            # Deudas sin venta asociada: deuda inicial y créditos de ruta
            cxc_sin_venta = CuentaPorCobrar.objects.filter(
                cliente=cliente, venta=None
            ).prefetch_related('origen_ruta')
            for cxc_ini in cxc_sin_venta:
                tipo_doc = _tipo_documento_cxc(cxc_ini)
                # Fecha propia del registro (editable en el admin), jamás "ahora"
                fecha_doc = cxc_ini.fecha_creacion or cxc_ini.fecha_vencimiento
                documentos.append({
                    "id": None,
                    "cxc_id": cxc_ini.id,
                    "fecha": _fecha_doc(fecha_doc),
                    "tipo": tipo_doc,
                    "monto": float(cxc_ini.monto_total),
                    "estado": cxc_ini.estado,
                    "es_deuda_inicial": tipo_doc == "DEUDA_INICIAL",
                    "saldo_pendiente": float(cxc_ini.saldo_pendiente),
                    "numero_factura": None,
                })

            # Ventas reales
            for v in ventas:
                cxc_relacionada = getattr(v, 'cuentaporcobrar', None)
                documentos.append({
                    "id": v.id,
                    "cxc_id": cxc_relacionada.id if cxc_relacionada else None,
                    "fecha": v.fecha,
                    "tipo": v.tipo,
                    "monto": float(v.total_principal),
                    "estado": v.estado,
                    "es_deuda_inicial": False,
                    "saldo_pendiente": float(cxc_relacionada.saldo_pendiente) if cxc_relacionada else 0.00,
                    "numero_factura": v.id,
                })

            # Ordenar por fecha descendente
            documentos.sort(
                key=lambda x: x['fecha'] or timezone.make_aware(datetime.min),
                reverse=True
            )

            # Pagos / abonos (compatibilidad con el frontend)
            pagos_data = []
            for p in pagos:
                tipo_doc = _tipo_documento_cxc(p.cuenta)
                pagos_data.append({
                    "id": p.id,
                    "fecha": p.fecha,
                    "monto": float(p.monto_abono_principal),
                    "monto_entregado_secundaria": float(p.monto_entregado_secundaria),
                    "referencia": p.referencia,
                    "metodo_id": p.metodo_id,
                    "metodo_nombre": p.metodo.nombre if p.metodo else None,
                    "moneda": p.metodo.moneda_referencia if p.metodo else None,
                    "origen": p.origen,
                    "usuario": p.usuario.username if p.usuario else None,
                    "tasa_cambio": float(p.tasa_cambio_pago),
                    "factura_id": p.cuenta.venta.id if p.cuenta.venta else None,
                    "cxc_id": p.cuenta.id,
                    "es_abono_deuda_inicial": tipo_doc == "DEUDA_INICIAL",
                    "tipo_documento_afectado": tipo_doc,
                })

            # ═══════════════════════════════════════════════════════
            # RECIBOS (un recibo = un acto de pago del cliente)
            # ═══════════════════════════════════════════════════════
            recibos = ReciboAbono.objects.filter(cliente=cliente).select_related('usuario').prefetch_related(
                'aplicaciones__cuenta__venta'
            ).order_by('-fecha')
            # Mapa de métodos para completar el desglose de registros antiguos
            # que solo guardaron el metodo_id (sin nombre ni moneda).
            metodos_map = {m.id: m for m in MetodoPago.objects.all()}
            recibos_data = []
            for r in recibos:
                desglose = []
                for item in (r.desglose_metodos or []):
                    if not isinstance(item, dict):
                        continue
                    metodo = metodos_map.get(item.get('metodo_id'))
                    equivalente = item.get('monto_equivalente_usd')
                    if equivalente is None:
                        equivalente = item.get('monto_equivalente_principal')
                    desglose.append({
                        'metodo_id': item.get('metodo_id'),
                        'metodo_nombre': item.get('metodo_nombre') or (metodo.nombre if metodo else None),
                        'moneda': item.get('moneda') or (metodo.moneda_referencia if metodo else None),
                        'monto_pagado': item.get('monto_pagado'),
                        'monto_equivalente_usd': equivalente,
                        'referencia': item.get('referencia') or '',
                    })

                aplicaciones = [{
                    "cxc_id": a.cuenta_id,
                    "venta_id": a.cuenta.venta_id if a.cuenta else None,
                    "monto_aplicado": float(a.monto_aplicado),
                    "saldo_despues": float(a.saldo_despues),
                    "origen_dinero": a.origen_dinero,
                } for a in r.aplicaciones.all()]

                recibos_data.append({
                    "id": r.id,
                    "fecha": r.fecha,
                    "monto_total_entregado": float(r.monto_total_entregado),
                    "total_aplicado": float(r.total_aplicado),
                    "sobrante_a_favor": float(r.sobrante_a_favor),
                    "tasa_cambio": float(r.tasa_cambio),
                    "origen": r.origen,
                    "referencia": r.referencia,
                    "facturas_afectadas": r.facturas_afectadas_count,
                    "usuario": r.usuario.username if r.usuario else None,
                    "desglose_metodos": desglose,
                    "aplicaciones": aplicaciones,
                })

            return Response({
                "cliente": data_cliente,
                "deuda_total": float(deuda_total),
                "limite_credito": float(cliente.limite_credito),
                "saldo_a_favor": float(cliente.saldo_a_favor),
                "deuda_inicial": float(cliente.deuda_inicial),
                "tasa_actual": tasa_actual,
                "facturas_pendientes": [{
                    "cxc_id": c.id,
                    "venta_id": c.venta.id if c.venta else None,
                    "tipo_origen": _tipo_documento_cxc(c),
                    "saldo_pendiente": float(c.saldo_pendiente),
                    # Fecha estable del documento (fecha de la venta o fecha del registro de la deuda)
                    "fecha": c.venta.fecha if c.venta else _fecha_doc(c.fecha_creacion or c.fecha_vencimiento),
                    "monto_total": float(c.monto_total),
                    "tipo_venta": c.venta.tipo if c.venta else "INICIAL",
                    "estado": c.estado
                } for c in cxc_pendientes.order_by('fecha_creacion', 'id')],
                "ventas": documentos,
                "recibos": recibos_data,
                "pagos": pagos_data,
            })
        except Cliente.DoesNotExist:
            return Response({"error": "Cliente no encontrado"}, status=404)
            
class ClienteUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def put(self, request, pk):
        try:
            cliente = Cliente.objects.get(pk=pk)
            serializer = ClienteSerializer(cliente, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data, status=status.HTTP_200_OK)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except Cliente.DoesNotExist:
            return Response({"error": "Cliente no encontrado"}, status=404)

class ProductoInventarioAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request):
        productos = Producto.objects.all().select_related('categoria', 'unidad_medida')
        data = []
        for p in productos:
            stock_total = InventarioAlmacen.objects.filter(producto=p).aggregate(total=Sum('stock_actual_unidades_base'))['total'] or 0.00
            data.append({
                "id": p.id,
                "codigo_base": p.codigo_base,
                "nombre": p.nombre,
                "categoria": p.categoria.nombre if p.categoria else "S/C",
                "costo": float(p.costo_base_moneda_principal),
                "stock_total": float(stock_total),
                "stock_inicial": float(p.stock_inicial),
                "unidad": p.unidad_medida.sigla if p.unidad_medida else "und",
                # >>> MEJORA INVENTARIO: valor monetario del stock <<<
                "valor_stock": float(stock_total) * float(p.costo_base_moneda_principal or 0),
            })
        return Response(data, status=status.HTTP_200_OK)

class ProductoDetalleHistorialAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request, pk):
        try:
            producto = Producto.objects.get(pk=pk)

            stock_almacenes = InventarioAlmacen.objects.filter(producto=producto).select_related('almacen')
            data_stock = [{"almacen": s.almacen.nombre, "cantidad": float(s.stock_actual_unidades_base)} for s in stock_almacenes]

            presentaciones = PresentacionProducto.objects.filter(producto=producto).select_related('unidad_medida')
            data_pres = [{
                "nombre": p.unidad_medida.nombre if p.unidad_medida else "Base", 
                "factor": float(p.factor_conversion), 
                "precio_usd": float(p.precio_venta_principal),
                "costo": float(p.costo_presentacion),
                "margen": float(p.margen_ganancia_porcentaje)
            } for p in presentaciones]

            # Historial de Movimientos
            ventas = DetalleVenta.objects.filter(
                presentacion__producto=producto, 
                venta__estado='PROCESADA'
            ).select_related('venta').order_by('-venta__fecha')[:30]

            compras = DetalleCompra.objects.filter(
                presentacion__producto=producto, 
                compra__estado='PROCESADA'
            ).select_related('compra').order_by('-compra__fecha')[:30]

            egresos = DetalleEgresoInventario.objects.filter(
                presentacion__producto=producto, 
                egreso__estado='PROCESADO'
            ).select_related('egreso').order_by('-egreso__fecha')[:30]

            movimientos = []

            # >>> NUEVO: Stock inicial como primer movimiento <<<
            if producto.stock_inicial > Decimal('0.00'):
                almacen_inicial = producto.almacen_inicial.nombre if producto.almacen_inicial else "Almacén por defecto"
                movimientos.append({
                    "fecha": producto.fecha_creacion,
                    "tipo": "ENTRADA",
                    "motivo": f"Stock Inicial - {almacen_inicial}",
                    "cantidad": float(producto.stock_inicial)
                })

            for v in ventas:
                cantidad_base = v.cantidad_presentacion * v.presentacion.factor_conversion
                movimientos.append({
                    "fecha": v.venta.fecha,
                    "tipo": "SALIDA",
                    "motivo": f"Venta #{v.venta.id}",
                    "cantidad": float(cantidad_base)
                })

            for c in compras:
                cantidad_base = c.cantidad_presentacion * c.presentacion.factor_conversion
                movimientos.append({
                    "fecha": c.compra.fecha,
                    "tipo": "ENTRADA",
                    "motivo": f"Compra #{c.compra.id} ({c.compra.proveedor.nombre})",
                    "cantidad": float(cantidad_base)
                })

            # >>> NUEVO: Movimientos de Rutas de Mercado <<<
            rutas = RutaMercadoDetalle.objects.filter(
                presentacion__producto=producto,
                ruta__estado='CERRADA'
            ).select_related('ruta', 'presentacion').order_by('-ruta__fecha')[:30]

            for rm in rutas:
                cantidad_base = rm.cantidad_vendida * rm.presentacion.factor_conversion
                if cantidad_base > 0:
                    movimientos.append({
                        "fecha": rm.ruta.fecha,
                        "tipo": "SALIDA",
                        "motivo": f"Ruta Mercado #{rm.ruta.id}",
                        "cantidad": float(cantidad_base)
                    })

            movimientos.sort(key=lambda x: x['fecha'], reverse=True)

            return Response({
                "producto": {
                    "nombre": producto.nombre,
                    "codigo": producto.codigo_base,
                    "unidad": producto.unidad_medida.sigla if producto.unidad_medida else "",
                    "stock_inicial": float(producto.stock_inicial)
                },
                "stock_por_almacen": data_stock,
                "presentaciones": data_pres,
                "movimientos": movimientos
            }, status=status.HTTP_200_OK)

        except Producto.DoesNotExist:
            return Response({"error": "Producto no encontrado"}, status=status.HTTP_404_NOT_FOUND)


# ==============================================================================
# MEJORAS INVENTARIO — Valorización total y desglose por presentación
# ==============================================================================
class InventarioResumenValorAPIView(APIView):
    """GET /inventario/resumen-valor/ — KPI de valor total del inventario."""
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request):
        # Agregación agrupada en SQL + Decimal en Python (preciso y sin riesgo
        # de overflow de multiplicar DECIMAL(15,4) x DECIMAL(15,4) en el motor).
        filas = InventarioAlmacen.objects.filter(almacen__activo=True).values(
            'producto_id', 'producto__costo_base_moneda_principal'
        ).annotate(stock=Sum('stock_actual_unidades_base'))

        valor_total = Decimal('0.00')
        productos_con_stock = 0
        for fila in filas:
            stock_fila = fila['stock'] or Decimal('0.00')
            if stock_fila > 0:
                productos_con_stock += 1
            valor_total += stock_fila * (
                fila['producto__costo_base_moneda_principal'] or Decimal('0.00')
            )

        almacenes_activos = Almacen.objects.filter(activo=True).count()

        return Response({
            'valor_total_usd': float(valor_total),
            'productos_con_stock': productos_con_stock,
            'almacenes_activos': almacenes_activos,
        }, status=status.HTTP_200_OK)


class ProductoDesgloseStockAPIView(APIView):
    """GET /inventario/productos/<pk>/desglose/ — desglose por presentación + por almacén."""
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request, pk):
        try:
            producto = Producto.objects.select_related('unidad_medida').get(pk=pk)
        except Producto.DoesNotExist:
            return Response({"error": "Producto no encontrado"}, status=status.HTTP_404_NOT_FOUND)

        total_global = InventarioAlmacen.objects.filter(
            producto=producto
        ).aggregate(total=Sum('stock_actual_unidades_base'))['total'] or Decimal('0.00')

        por_almacen = []
        for inv in InventarioAlmacen.objects.filter(
            producto=producto
        ).select_related('almacen'):
            por_almacen.append({
                'almacen_id': inv.almacen.id,
                'almacen': inv.almacen.nombre,
                'stock_base': float(inv.stock_actual_unidades_base),
                'desglose': desglosar_stock(producto, inv.stock_actual_unidades_base)['desglose'],
            })

        return Response({
            'producto': {
                'id': producto.id,
                'codigo': producto.codigo_base,
                'nombre': producto.nombre,
                'unidad_base': producto.unidad_medida.sigla if producto.unidad_medida else 'und',
            },
            'stock_total_base': float(total_global),
            'valor_total': float(total_global * producto.costo_base_moneda_principal),
            'desglose_global': desglosar_stock(producto, total_global),
            'por_almacen': por_almacen,
        }, status=status.HTTP_200_OK)

class ProveedorListCreateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request):
        proveedores = Proveedor.objects.all().order_by('nombre')
        serializer = ProveedorSerializer(proveedores, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        serializer = ProveedorSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ProveedorUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def put(self, request, pk):
        try:
            proveedor = Proveedor.objects.get(pk=pk)
            serializer = ProveedorSerializer(proveedor, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data, status=status.HTTP_200_OK)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except Proveedor.DoesNotExist:
            return Response({"error": "Proveedor no encontrado"}, status=status.HTTP_404_NOT_FOUND)

class ProveedorDetalleHistorialAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def get(self, request, pk):
        try:
            proveedor = Proveedor.objects.get(pk=pk)
            compras = Compra.objects.filter(proveedor=proveedor).order_by('-fecha')
            pagos = PagoCuentaPagar.objects.filter(cuenta__proveedor=proveedor).order_by('-fecha')
            cxp_pendientes = CuentaPorPagar.objects.filter(proveedor=proveedor, estado__in=['PENDIENTE', 'VENCIDA'])

            config = ConfiguracionGlobal.objects.first()
            tasa_actual = float(config.tasa_cambio_actual) if config else 1.00

            deuda_total = cxp_pendientes.aggregate(total=Sum('saldo_pendiente'))['total'] or 0.00

            return Response({
                "proveedor": ProveedorSerializer(proveedor).data,
                "deuda_total": float(deuda_total),
                "limite_credito": float(proveedor.limite_credito),
                "tasa_actual": tasa_actual,
                "facturas_pendientes": [{
                    "cxp_id": c.id,
                    "compra_id": c.compra.id,
                    "saldo_pendiente": float(c.saldo_pendiente)
                } for c in cxp_pendientes],
                "compras": [{"id": c.id, "fecha": c.fecha, "tipo": c.tipo, "monto": float(c.total_principal), "estado": c.estado} for c in compras],
                "pagos": [{"id": p.id, "fecha": p.fecha, "monto": float(p.monto_abono_principal), "referencia": p.referencia, "factura_id": p.cuenta.compra.id} for p in pagos]
            })
        except Proveedor.DoesNotExist:
            return Response({"error": "Proveedor no encontrado"}, status=status.HTTP_404_NOT_FOUND)

class RegistrarAbonoCxPAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    @transaction.atomic
    def post(self, request):
        serializer = PagoCuentaPagarSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            try:
                pago = serializer.save()
                pago.procesar_pago()
                return Response({"mensaje": "Abono registrado exitosamente"}, status=status.HTTP_201_CREATED)
            except ValueError as e:
                return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ConceptoEgresoListAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        conceptos = ConceptoEgreso.objects.filter(activo=True)
        serializer = ConceptoEgresoSerializer(conceptos, many=True)
        return Response(serializer.data)

class RegistrarEgresoCajaAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def post(self, request):
        serializer = EgresoCajaSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response({"mensaje": "Egreso de efectivo registrado correctamente."}, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class RegistrarEgresoInventarioAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def post(self, request):
        serializer = EgresoInventarioSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            try:
                egreso = serializer.save()
                egreso.procesar_egreso()
                return Response({
                    "mensaje": "Egreso de inventario procesado con éxito.",
                    "egreso_id": egreso.id
                }, status=status.HTTP_201_CREATED)
            except ValueError as e:
                return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ActualizarCostosProductosAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    @transaction.atomic
    def post(self, request):
        cambios = request.data.get('cambios', [])
        for cambio in cambios:
            presentacion_id = cambio.get('presentacion_id')
            nuevo_costo_pres = Decimal(str(cambio.get('nuevo_costo')))

            try:
                presentacion = PresentacionProducto.objects.select_related('producto').get(pk=presentacion_id)
                producto = presentacion.producto

                if presentacion.factor_conversion > 0:
                    producto.costo_base_moneda_principal = nuevo_costo_pres / presentacion.factor_conversion
                    producto.save(update_fields=['costo_base_moneda_principal'])
            except PresentacionProducto.DoesNotExist:
                continue

        return Response({"mensaje": "Costos maestros actualizados correctamente."}, status=status.HTTP_200_OK)

class DetalleVentaFacturaAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            venta = Venta.objects.get(pk=pk)
            detalles = venta.detalles.all().select_related('presentacion__producto', 'presentacion__unidad_medida')
            pagos = venta.pagos.all().select_related('metodo')

            productos_data = []
            for d in detalles:
                productos_data.append({
                    "producto": d.presentacion.producto.nombre,
                    "presentacion": d.presentacion.unidad_medida.nombre if d.presentacion.unidad_medida else "Unidad",
                    "cantidad": float(d.cantidad_presentacion),
                    "precio_unitario": float(d.precio_unitario_aplicado),
                    "subtotal": float(d.subtotal)
                })

            pagos_data = []
            for p in pagos:
                pagos_data.append({
                    "metodo": p.metodo.nombre,
                    "monto_pagado": float(p.monto_pagado),
                    "monto_usd": float(p.monto_equivalente_principal),
                    "referencia": p.referencia or "S/R"
                })

            return Response({
                "id": venta.id,
                "fecha": venta.fecha,
                "tipo": venta.tipo,
                "estado": venta.estado,
                "subtotal_principal": float(venta.subtotal_principal),
                "total_impuestos_principal": float(venta.total_impuestos_principal),
                "total_principal": float(venta.total_principal),
                "total_secundaria": float(venta.total_secundaria),
                "tasa_cambio": float(venta.tasa_cambio_historica),
                "productos": productos_data,
                "pagos": pagos_data
            }, status=status.HTTP_200_OK)
        except Venta.DoesNotExist:
            return Response({"error": "Factura no encontrada"}, status=status.HTTP_404_NOT_FOUND)

# REEMPLAZAR la clase TasaStatusAPIView completa
class TasaStatusAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        config = ConfiguracionGlobal.objects.first()
        if not config:
            return Response({"error": "No existe configuración global"}, status=status.HTTP_400_BAD_REQUEST)

        hoy = timezone.localdate()
        requiere = True
        if config.tasa_actualizada_el:
            requiere = timezone.localdate(config.tasa_actualizada_el) != hoy

        data = {
            "tasa_cambio_actual": float(config.tasa_cambio_actual),
            "tasa_actualizada_el": config.tasa_actualizada_el.isoformat() if config.tasa_actualizada_el else None,
            "requiere_actualizacion": requiere,
            "moneda_principal": config.moneda_principal,
            "moneda_secundaria": config.moneda_secundaria,
            "permitir_stock_negativo": config.permitir_stock_negativo,
            "cajero_puede_cambiar_precio": config.cajero_puede_cambiar_precio,
            # >>> FASE 1.5: políticas de vuelto (para el POS) <<<
            "permitir_vuelto_a_saldo_favor": config.permitir_vuelto_a_saldo_favor,
            "permitir_vuelto_a_cxc": config.permitir_vuelto_a_cxc,
            "vuelto_obligatorio_efectivo": config.vuelto_obligatorio_efectivo,
            # >>> FASE 1.6: configuración de tasas (para el POS) <<<
            "usar_tasa_bcv": config.usar_tasa_bcv,
            "mostrar_diferencia_tasa_en_pos": config.mostrar_diferencia_tasa_en_pos,
            "alertar_si_diferencia_tasa_supera": float(config.alertar_si_diferencia_tasa_supera),
        }

        # FASE 1.6: bloque informativo de la tasa BCV del día.
        # Solo se consulta si usar_tasa_bcv=True (cero llamadas externas si está apagado).
        if config.usar_tasa_bcv:
            tasa_hoy = TasaCambioDiaria.objects.filter(fecha=hoy).first()
            if tasa_hoy and tasa_hoy.tasa_bcv:
                data["tasa_bcv_hoy"] = float(tasa_hoy.tasa_bcv)
                data["tasa_bcv_fuente"] = tasa_hoy.tasa_bcv_fuente
                data["tasa_bcv_obtenida_el"] = tasa_hoy.tasa_bcv_obtenida_el.isoformat() if tasa_hoy.tasa_bcv_obtenida_el else None
                data["tasa_bcv_es_manual"] = tasa_hoy.tasa_bcv_es_manual
                data["diferencia_pct"] = float(tasa_hoy.diferencia_porcentual or 0)
            else:
                # Consulta en vivo (con cache de 1h) si aún no está registrada hoy
                resultado = ProveedorTasaBCV.consultar(config.bcv_timeout_segundos)
                if resultado:
                    tasa_bcv = resultado['tasa']
                    data["tasa_bcv_hoy"] = float(tasa_bcv)
                    data["tasa_bcv_fuente"] = resultado['fuente']
                    data["tasa_bcv_obtenida_el"] = resultado['obtenida_el'].isoformat()
                    data["tasa_bcv_es_manual"] = False
                    data["diferencia_pct"] = float(
                        ((config.tasa_cambio_actual - tasa_bcv) / tasa_bcv) * 100
                    )
                else:
                    data["tasa_bcv_hoy"] = None
                    data["tasa_bcv_error"] = "No se pudo consultar la tasa BCV"

        return Response(data)

class ActualizarTasaAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def put(self, request):
        config = ConfiguracionGlobal.objects.first()
        if not config:
            return Response({"error": "No existe configuración global"}, status=status.HTTP_400_BAD_REQUEST)

        nueva_tasa = request.data.get('tasa_cambio_actual')
        if nueva_tasa is None:
            return Response({"error": "Debes enviar tasa_cambio_actual"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            nueva_tasa = Decimal(str(nueva_tasa))
        except Exception:
            return Response({"error": "tasa_cambio_actual inválida"}, status=status.HTTP_400_BAD_REQUEST)
        if nueva_tasa <= 0:
            return Response({"error": "La tasa debe ser mayor a 0"}, status=status.HTTP_400_BAD_REQUEST)

        # FASE 1.6: campos opcionales (retrocompatibles: el POS viejo no los envía)
        motivo = str(request.data.get('motivo_diferencia', '') or '').strip()
        tasa_bcv_manual = request.data.get('tasa_bcv_manual')
        if tasa_bcv_manual not in (None, ''):
            try:
                tasa_bcv_manual = Decimal(str(tasa_bcv_manual))
            except Exception:
                return Response({"error": "tasa_bcv_manual inválida"}, status=status.HTTP_400_BAD_REQUEST)
            if tasa_bcv_manual <= 0:
                return Response({"error": "tasa_bcv_manual debe ser mayor a 0"}, status=status.HTTP_400_BAD_REQUEST)
        else:
            tasa_bcv_manual = None

        try:
            with transaction.atomic():
                # 1. Actualizar configuración global (siempre, igual que antes)
                config.tasa_cambio_actual = nueva_tasa
                config.tasa_actualizada_el = timezone.now()
                config.save()

                # 2. FASE 1.6: registrar en el historial diario de tasas
                respuesta_bcv = None
                if config.registrar_historial_tasas:
                    hoy = timezone.localdate()
                    existente = TasaCambioDiaria.objects.filter(fecha=hoy).first()

                    if tasa_bcv_manual is not None:
                        # Entrada explícita del usuario: siempre gana (queda como manual)
                        tasa_bcv = tasa_bcv_manual
                        fuente = 'manual'
                        obtenida_el = timezone.now()
                        es_manual = True
                    elif config.usar_tasa_bcv:
                        # Si ya hay una tasa BCV guardada hoy, se respeta
                        if existente and existente.tasa_bcv:
                            tasa_bcv = existente.tasa_bcv
                            fuente = existente.tasa_bcv_fuente
                            obtenida_el = existente.tasa_bcv_obtenida_el
                            es_manual = existente.tasa_bcv_es_manual
                        else:
                            resultado = ProveedorTasaBCV.consultar(config.bcv_timeout_segundos)
                            if resultado:
                                tasa_bcv = resultado['tasa']
                                fuente = resultado['fuente']
                                obtenida_el = resultado['obtenida_el']
                                es_manual = False
                            else:
                                tasa_bcv = None
                                fuente = ''
                                obtenida_el = None
                                es_manual = False
                    else:
                        tasa_bcv = None
                        fuente = ''
                        obtenida_el = None
                        es_manual = False

                    TasaCambioDiaria.objects.update_or_create(
                        fecha=hoy,
                        defaults={
                            'tasa_bcv': tasa_bcv,
                            'tasa_bcv_fuente': fuente or '',
                            'tasa_bcv_obtenida_el': obtenida_el,
                            'tasa_bcv_es_manual': es_manual,
                            'tasa_negocio': nueva_tasa,
                            'tasa_negocio_motivo': motivo,
                            'usuario_actualizo': request.user,
                        }
                    )

                    if tasa_bcv:
                        diferencia_pct = ((nueva_tasa - tasa_bcv) / tasa_bcv) * 100
                        umbral = config.alertar_si_diferencia_tasa_supera
                        respuesta_bcv = {
                            'tasa_bcv': float(tasa_bcv),
                            'fuente': fuente,
                            'es_manual': es_manual,
                            'diferencia_pct': float(diferencia_pct),
                            'alerta': bool(umbral > 0 and abs(diferencia_pct) > umbral),
                        }

            return Response({
                "mensaje": "Tasa actualizada correctamente",
                "tasa_cambio_actual": float(config.tasa_cambio_actual),
                "tasa_actualizada_el": config.tasa_actualizada_el.isoformat(),
                "bcv": respuesta_bcv,  # None si no se consultó / no hubo tasa BCV
            })
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


# ==============================================================================
# FASE 1.6 — Historial de tasas + consulta BCV (Anexo B.6)
# ==============================================================================
class TasaBCVActualAPIView(APIView):
    """GET /config/tasa-bcv/actual/?force=1 — consulta en vivo (cache 1h)."""
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        config = ConfiguracionGlobal.objects.first()
        if not config:
            return Response({"error": "No existe configuración global"}, status=status.HTTP_400_BAD_REQUEST)
        if not config.usar_tasa_bcv:
            return Response(
                {"error": "La consulta BCV está desactivada (usar_tasa_bcv=False)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        force = str(request.query_params.get('force', '')).lower() in ('1', 'true', 'yes')
        resultado = ProveedorTasaBCV.consultar(config.bcv_timeout_segundos, force=force)
        if not resultado:
            return Response(
                {"error": "No se pudo consultar la tasa BCV"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        tasa_bcv = resultado['tasa']
        diferencia = None
        if tasa_bcv > 0:
            diferencia = ((config.tasa_cambio_actual - tasa_bcv) / tasa_bcv) * 100

        return Response({
            "tasa_bcv": float(tasa_bcv),
            "fuente": resultado['fuente'],
            "obtenida_el": resultado['obtenida_el'].isoformat(),
            "cache": resultado.get('cache', False),
            "tasa_negocio": float(config.tasa_cambio_actual),
            "diferencia_pct": float(diferencia) if diferencia is not None else None,
        })


class TasaHistoricoAPIView(APIView):
    """GET /config/tasas/historico/?desde=YYYY-MM-DD&hasta=YYYY-MM-DD"""
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        queryset = TasaCambioDiaria.objects.all().order_by('-fecha')

        desde = request.query_params.get('desde')
        hasta = request.query_params.get('hasta')
        try:
            if desde:
                queryset = queryset.filter(fecha__gte=datetime.strptime(desde, '%Y-%m-%d').date())
            if hasta:
                queryset = queryset.filter(fecha__lte=datetime.strptime(hasta, '%Y-%m-%d').date())
        except ValueError:
            return Response(
                {"error": "Formato de fecha inválido (usa YYYY-MM-DD)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = [{
            "fecha": fila.fecha.isoformat(),
            "tasa_bcv": float(fila.tasa_bcv) if fila.tasa_bcv is not None else None,
            "tasa_bcv_fuente": fila.tasa_bcv_fuente,
            "tasa_bcv_es_manual": fila.tasa_bcv_es_manual,
            "tasa_negocio": float(fila.tasa_negocio),
            "tasa_negocio_motivo": fila.tasa_negocio_motivo,
            "diferencia_pct": float(fila.diferencia_porcentual) if fila.diferencia_porcentual is not None else None,
            "usuario_actualizo": fila.usuario_actualizo.username if fila.usuario_actualizo else None,
        } for fila in queryset]

        return Response({"resultados": data, "total": len(data)})


class TasaDiaDetalleAPIView(APIView):
    """GET /config/tasas/<fecha>/ — detalle de un día específico (YYYY-MM-DD)."""
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, fecha):
        try:
            fecha_dt = datetime.strptime(fecha, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {"error": "Formato de fecha inválido (usa YYYY-MM-DD)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        fila = TasaCambioDiaria.objects.filter(fecha=fecha_dt).first()
        if not fila:
            return Response({"error": "No hay tasa registrada para esa fecha"}, status=status.HTTP_404_NOT_FOUND)

        return Response({
            "fecha": fila.fecha.isoformat(),
            "tasa_bcv": float(fila.tasa_bcv) if fila.tasa_bcv is not None else None,
            "tasa_bcv_fuente": fila.tasa_bcv_fuente,
            "tasa_bcv_obtenida_el": fila.tasa_bcv_obtenida_el.isoformat() if fila.tasa_bcv_obtenida_el else None,
            "tasa_bcv_es_manual": fila.tasa_bcv_es_manual,
            "tasa_negocio": float(fila.tasa_negocio),
            "tasa_negocio_motivo": fila.tasa_negocio_motivo,
            "diferencia_pct": float(fila.diferencia_porcentual) if fila.diferencia_porcentual is not None else None,
            "diferencia_absoluta": float(fila.diferencia_absoluta) if fila.diferencia_absoluta is not None else None,
            "usuario_actualizo": fila.usuario_actualizo.username if fila.usuario_actualizo else None,
            "creado_el": fila.creado_el.isoformat(),
            "actualizado_el": fila.actualizado_el.isoformat(),
        })


class BorradorFacturaListCreateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        borradores = BorradorFactura.objects.all().select_related('cliente', 'cajero')
        serializer = BorradorFacturaSerializer(borradores, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = BorradorFacturaSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save(cajero=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CargarBorradorAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def post(self, request, pk):
        try:
            borrador = BorradorFactura.objects.get(pk=pk)
            data = BorradorFacturaSerializer(borrador).data
            data['carrito_json'] = borrador.carrito_json
            borrador.delete()
            return Response(data)
        except BorradorFactura.DoesNotExist:
            return Response({"error": "Borrador no encontrado"}, status=status.HTTP_404_NOT_FOUND)

# ==============================================================================
# RUTAS DE MERCADO
# ==============================================================================

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Protection
from openpyxl.utils import get_column_letter
from django.http import HttpResponse
from django.db import transaction


class GenerarExcelRutaAPIView(APIView):
    """
    POST /api/v1/rutas/generar-excel/
    Genera un .xlsx listo para llevar al mercado.
    Body: {"tipo": "TODOS"|"CON_STOCK"|"MANUAL", "productos_ids": [], "incluir_precio_sugerido": true, "tasa_cambio": 742.22}
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def post(self, request):
        tipo = request.data.get('tipo', 'TODOS')
        incluir_precio = request.data.get('incluir_precio_sugerido', True)
        tasa = Decimal(str(request.data.get('tasa_cambio', 1)))

        # Obtener presentaciones según filtro
        if tipo == 'CON_STOCK':
            presentaciones = PresentacionProducto.objects.filter(
                producto__stock_por_almacen__stock_actual_unidades_base__gt=0
            ).distinct().select_related('producto', 'unidad_medida')
        elif tipo == 'MANUAL':
            ids = request.data.get('productos_ids', [])
            presentaciones = PresentacionProducto.objects.filter(id__in=ids).select_related('producto', 'unidad_medida')
        else:
            presentaciones = PresentacionProducto.objects.all().select_related('producto', 'unidad_medida')

        if not presentaciones.exists():
            return Response({"error": "No se encontraron productos con el filtro seleccionado."}, status=400)

        wb = Workbook()
        ws = wb.active
        ws.title = "Ruta de Mercado"

        # Hoja oculta con tasa
        ws_config = wb.create_sheet(title="Config")
        ws_config['A1'] = 'TASA_CAMBIO'
        ws_config['B1'] = float(tasa)
        ws_config.sheet_state = 'hidden'

        # Encabezados (ID oculto pero presente para importación exacta)
        headers = ['ID', 'PRODUCTO', 'SALIDA', 'ENTRADA', 'VENDIDO', 'PRECIO BS', 'PRECIO $', 'TOTAL BS', 'TOTAL $']
        ws.append(headers)

        # Estilo header
        header_fill = PatternFill(start_color='2C3E50', end_color='2C3E50', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')

        # Filas de productos
        for idx, pres in enumerate(presentaciones, start=2):
            unidad = pres.unidad_medida.nombre if pres.unidad_medida else "Base"
            factor = int(pres.factor_conversion) if pres.factor_conversion % 1 == 0 else float(pres.factor_conversion)
            nombre = f"{pres.producto.nombre} ({unidad} x{factor})"
            precio_bs = ''
            if incluir_precio:
                # Precio sugerido: precio_venta_principal (USD) * tasa = BS
                precio_bs = float(pres.precio_venta_principal) * float(tasa)

            ws.append([
                pres.id,                      # ID (referencia exacta, no editable)
                nombre,
                None,                         # Salida (editable)
                None,                         # Entrada (editable)
                f'=C{idx}-D{idx}',            # Vendido
                precio_bs,                    # Precio BS (editable, sugerido)
                f"=F{idx}/'Config'!B$1",         # Precio $
                f'=E{idx}*F{idx}',                # Total BS
                f'=E{idx}*G{idx}',            # Total $
            ])

        ws.column_dimensions['A'].width = 8   # ID
        ws.column_dimensions['B'].width = 45  # Producto
        for col in ['C', 'D', 'E', 'F', 'G', 'H']:
            ws.column_dimensions[col].width = 16

        # Proteger fórmulas (solo Salida, Entrada, Precio BS son editables)
        for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
            row[0].protection = Protection(locked=True)   # ID
            row[1].protection = Protection(locked=True)   # Producto
            row[2].protection = Protection(locked=False)  # Salida
            row[3].protection = Protection(locked=False)  # Entrada
            row[4].protection = Protection(locked=True)   # Vendido (fórmula)
            row[5].protection = Protection(locked=False)  # Precio BS
            row[6].protection = Protection(locked=True)   # Precio $ (fórmula)
            row[7].protection = Protection(locked=True)   # Total $ (fórmula)

        ws.protection.sheet = True
##        ws.protection.password = None  # Solo protección visual, sin contraseña

        # Respuesta como descarga
        fecha_str = timezone.now().strftime('%Y%m%d_%H%M')
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename=ruta_mercado_{fecha_str}.xlsx'
        wb.save(response)
        return response


class ImportarExcelRutaAPIView(APIView):
    """
    POST /api/v1/rutas/importar-excel/
    Recibe un archivo .xlsx y devuelve JSON con los detalles pre-llenados.
    Form-data: archivo=<file>, tasa_cambio=742.22
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def post(self, request):
        archivo = request.FILES.get('archivo')
        if not archivo:
            return Response({"error": "Debes subir un archivo .xlsx"}, status=400)

        tasa = Decimal(str(request.data.get('tasa_cambio', 1)))

        try:
            from openpyxl import load_workbook
            wb = load_workbook(filename=io.BytesIO(archivo.read()), data_only=True)
        except Exception as e:
            return Response({"error": f"No se pudo leer el archivo: {str(e)}"}, status=400)

        if 'Config' in wb.sheetnames:
            ws_config = wb['Config']
            tasa_excel = ws_config['B1'].value
            if tasa_excel:
                try:
                    tasa = Decimal(str(tasa_excel))
                except:
                    pass

        ws = wb['Ruta de Mercado'] if 'Ruta de Mercado' in wb.sheetnames else wb.active

        detalles = []
        no_encontrados = []

        def safe_decimal(val, default=Decimal('0.00')):
            if val is None or val == '':
                return default
            try:
                if isinstance(val, float):
                    val = round(val, 2)
                return Decimal(str(val))
            except Exception:
                return default

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            try:
                if not row or not row[0]:
                    continue

                presentacion_id = None
                if row[0] is not None:
                    try:
                        presentacion_id = int(row[0])
                    except (ValueError, TypeError):
                        presentacion_id = None

                nombre_producto = str(row[1]).strip() if row[1] else ''
                salida = safe_decimal(row[2])
                entrada = safe_decimal(row[3])
                precio_bs = safe_decimal(row[5])

                presentacion = None
                if presentacion_id:
                    try:
                        presentacion = PresentacionProducto.objects.select_related('producto').get(id=presentacion_id)
                    except PresentacionProducto.DoesNotExist:
                        presentacion = None

                if not presentacion and nombre_producto:
                    presentacion = PresentacionProducto.objects.filter(
                        Q(producto__nombre__icontains=nombre_producto) |
                        Q(unidad_medida__nombre__icontains=nombre_producto)
                    ).select_related('producto').first()

                if not presentacion:
                    no_encontrados.append(nombre_producto or f"ID {presentacion_id}")
                    continue

                vendido = salida - entrada if salida > entrada else Decimal('0.00')
                precio_usd = precio_bs / tasa if tasa > 0 else Decimal('0.00')
                subtotal_usd = vendido * precio_usd

                unidad_nombre = presentacion.unidad_medida.nombre if presentacion.unidad_medida else 'Base'
                nombre_completo = f"{presentacion.producto.nombre} ({unidad_nombre} x{presentacion.factor_conversion})"

                detalles.append({
                    "presentacion_id": presentacion.id,
                    "nombre_producto": nombre_completo,
                    "cantidad_salida": float(salida),
                    "cantidad_entrada": float(entrada),
                    "cantidad_vendida": float(vendido),
                    "precio_venta_bs": float(precio_bs),
                    "precio_venta_usd": float(precio_usd),
                    "subtotal_usd": float(subtotal_usd),
                })

            except Exception as e:
                logger.warning("Error procesando fila %s: %s", row_idx, e)
                continue

        return Response({
            "tasa_cambio": float(tasa),
            "detalles_encontrados": len(detalles),
            "detalles": detalles,
            "no_encontrados": no_encontrados
        })

class RutaMercadoListCreateAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        rutas = RutaMercado.objects.all().select_related('usuario', 'almacen').prefetch_related(
            'detalles__presentacion__producto',
            'creditos__cliente',
            'pagos__metodo',
            'gastos__concepto'
        )
        serializer = RutaMercadoSerializer(rutas, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = RutaMercadoSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class RutaMercadoDetalleAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            ruta = RutaMercado.objects.prefetch_related(
                'detalles__presentacion__producto',
                'creditos__cliente',
                'pagos__metodo',
                'gastos__concepto'
            ).get(pk=pk)
            serializer = RutaMercadoSerializer(ruta)
            return Response(serializer.data)
        except RutaMercado.DoesNotExist:
            return Response({"error": "Ruta no encontrada"}, status=404)

    def put(self, request, pk):
        try:
            ruta = RutaMercado.objects.get(pk=pk)
            if ruta.estado == 'CERRADA' and 'estado' not in request.data:
                # Si está cerrada, no permitir cambiar detalles de productos
                pass  # El serializer maneja la lógica
            serializer = RutaMercadoSerializer(ruta, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data)
            return Response(serializer.errors, status=400)
        except RutaMercado.DoesNotExist:
            return Response({"error": "Ruta no encontrada"}, status=404)

    def delete(self, request, pk):
        try:
            ruta = RutaMercado.objects.get(pk=pk)
            if ruta.estado == 'CERRADA':
                return Response({"error": "No puedes eliminar una ruta cerrada."}, status=400)
            ruta.delete()
            return Response({"mensaje": "Ruta eliminada."}, status=204)
        except RutaMercado.DoesNotExist:
            return Response({"error": "Ruta no encontrada"}, status=404)


class CerrarRutaMercadoAPIView(APIView):
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def post(self, request, pk):
        try:
            ruta = RutaMercado.objects.prefetch_related('detalles', 'creditos').get(pk=pk)
            ruta.cerrar_ruta()
            return Response({
                "mensaje": "Ruta cerrada exitosamente.",
                "ruta": RutaMercadoSerializer(ruta).data
            })
        except RutaMercado.DoesNotExist:
            return Response({"error": "Ruta no encontrada"}, status=404)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)
        except Exception as e:
            return Response({"error": f"Error al cerrar la ruta: {str(e)}"}, status=500)


class ReabrirRutaMercadoAPIView(APIView):
    """
    Reabre una ruta cerrada (solo ADMIN/GERENTE).
    Revierte inventario y elimina CxC generadas (si no tienen pagos).
    """
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    def post(self, request, pk):
        try:
            with transaction.atomic():
                ruta = RutaMercado.objects.prefetch_related('detalles', 'creditos__cuenta_cobrar').get(pk=pk)

                if ruta.estado != 'CERRADA':
                    return Response({"error": "La ruta no está cerrada."}, status=400)

                # 1. Revertir inventario (sumar de vuelta lo vendido)
                for detalle in ruta.detalles.all():
                    cantidad_base = detalle.cantidad_vendida * detalle.presentacion.factor_conversion
                    if cantidad_base > 0:
                        inventario = InventarioAlmacen.objects.get(
                            producto=detalle.presentacion.producto,
                            almacen=ruta.almacen
                        )
                        inventario.stock_actual_unidades_base += cantidad_base
                        inventario.save()

                # 2. Eliminar CxC generadas (solo si no tienen pagos)
                for credito in ruta.creditos.all():
                    if credito.cuenta_cobrar:
                        # Verificar que no tenga pagos
                        if not credito.cuenta_cobrar.pagos.exists():
                            credito.cuenta_cobrar.delete()
                            credito.cuenta_cobrar = None
                            credito.save()
                        else:
                            return Response({
                                "error": f"No se puede reabrir: el crédito de {credito.cliente.nombre} ya tiene pagos registrados."
                            }, status=400)

                # 3. Limpiar costos congelados: al volver a cerrar se toma el
                #    costo vigente en ese momento.
                ruta.detalles.update(
                    costo_unitario_usd=None,
                    costo_total_usd=None,
                    utilidad_usd=None,
                    margen_porcentaje=None,
                )

                # 4. Cambiar estado
                ruta.estado = 'BORRADOR'
                ruta.costo_congelado_el = None
                ruta.save(update_fields=['estado', 'costo_congelado_el'])

                return Response({
                    "mensaje": "Ruta reabierta. Inventario restaurado y CxC eliminadas.",
                    "ruta": RutaMercadoSerializer(ruta).data
                })
        except RutaMercado.DoesNotExist:
            return Response({"error": "Ruta no encontrada"}, status=404)
        except Exception as e:
            return Response({"error": str(e)}, status=500)

class AlmacenListAPIView(APIView):
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        almacenes = Almacen.objects.filter(activo=True)
        data = [{"id": a.id, "nombre": a.nombre} for a in almacenes]
        return Response(data)

class CatalogoRutaMercadoAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        presentaciones = PresentacionProducto.objects.all().select_related(
            'producto', 'unidad_medida'
        )
        serializer = PresentacionProductoSerializer(presentaciones, many=True)
        return Response(serializer.data)

class VentasTurnoAPIView(APIView):
    """
    GET /api/v1/pos/ventas-turno/
    Devuelve solo las facturas PROCESADAS del turno (sesión de caja ABIERTA)
    del usuario logueado. Incluye resumen de pagos para la lista.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        sesion = SesionCaja.objects.filter(
            usuario=request.user, estado='ABIERTA'
        ).first()

        if not sesion:
            return Response(
                {"error": "No tienes una caja abierta."},
                status=status.HTTP_400_BAD_REQUEST
            )

        ventas = Venta.objects.filter(
            sesion_caja=sesion,
            usuario=request.user,
            estado='PROCESADA'
        ).select_related('cliente').prefetch_related(
            'pagos__metodo', 'detalles'
        ).order_by('-fecha')

        data = []
        for v in ventas:
            pagos_resumen = []
            for p in v.pagos.all():
                pagos_resumen.append({
                    "metodo": p.metodo.nombre,
                    "monto": float(p.monto_pagado),
                    "moneda": p.metodo.moneda_referencia
                })

            data.append({
                "id": v.id,
                "fecha": timezone.localtime(v.fecha).strftime("%d/%m/%Y %H:%M:%S"),
                "cliente": v.cliente.nombre,
                "tipo": v.tipo,
                "total_usd": float(v.total_principal),
                "total_bs": float(v.total_secundaria),
                "tasa": float(v.tasa_cambio_historica),
                "items_count": v.detalles.count(),
                "pagos": pagos_resumen
            })

        return Response(data, status=status.HTTP_200_OK)

class ReciboAbonoDetalleAPIView(APIView):
    """
    GET /api/v1/cxc/recibos/<id>/
    Devuelve el detalle completo de un recibo: métodos, facturas pagadas, saldos, etc.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            recibo = ReciboAbono.objects.prefetch_related(
                'aplicaciones__cuenta__venta',
                'aplicaciones__cuenta__cliente'
            ).select_related('cliente', 'usuario', 'venta_origen').get(pk=pk)
            
            serializer = ReciboAbonoDetalleSerializer(recibo)
            return Response(serializer.data, status=status.HTTP_200_OK)
            
        except ReciboAbono.DoesNotExist:
            return Response({"error": "Recibo no encontrado."}, status=status.HTTP_404_NOT_FOUND)

# ==============================================================================
# TOMA FÍSICA DE INVENTARIO - API VIEWS
# ==============================================================================

class CrearTomaFisicaAPIView(APIView):
    """
    POST /api/v1/inventarios/tomas/
    Crea una nueva toma física según el tipo seleccionado.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def post(self, request):
        serializer = CrearTomaFisicaSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        almacen_id = serializer.validated_data['almacen_id']
        tipo = serializer.validated_data['tipo']
        cantidad_muestra = serializer.validated_data.get('cantidad_muestra', 10)
        productos_ids = serializer.validated_data.get('productos_ids', [])
        observacion = serializer.validated_data.get('observacion', '')

        try:
            almacen = Almacen.objects.get(pk=almacen_id, activo=True)
        except Almacen.DoesNotExist:
            return Response({"error": "Almacén no encontrado o inactivo."}, status=404)

        # Crear cabecera
        toma = TomaFisica.objects.create(
            almacen=almacen,
            usuario=request.user,
            tipo=tipo,
            cantidad_muestra=cantidad_muestra if tipo == 'MUESTRA_ALEATORIA' else 0,
            observacion=observacion
        )

        # Obtener productos según tipo
        inventarios = InventarioAlmacen.objects.filter(almacen=almacen).select_related('producto')

        if tipo == 'COMPLETO':
            items = list(inventarios)
        elif tipo == 'MUESTRA_ALEATORIA':
            items = list(inventarios)
            if len(items) > cantidad_muestra:
                items = random.sample(items, cantidad_muestra)
        elif tipo == 'POR_PRODUCTO':
            if not productos_ids:
                toma.delete()
                return Response({"error": "Debes seleccionar al menos un producto."}, status=400)
            items = list(inventarios.filter(producto_id__in=productos_ids))
        elif tipo == 'EXCEL':
            # Para EXCEL, creamos líneas vacías que se llenarán después
            # Por ahora creamos para todos los productos como plantilla
            items = list(inventarios)
        else:
            items = list(inventarios)

        # Crear detalles
        for inv in items:
            costo = inv.producto.costo_base_moneda_principal or Decimal('0.0000')
            DetalleTomaFisica.objects.create(
                toma_fisica=toma,
                producto=inv.producto,
                stock_teorico=inv.stock_actual_unidades_base,
                stock_fisico=Decimal('0.0000'),
                costo_unitario_snapshot=costo
            )

        toma.calcular_totales()
        toma.save()

        return Response({
            "mensaje": f"Toma física #{toma.id} creada exitosamente.",
            "toma_id": toma.id,
            "tipo": tipo,
            "lineas_creadas": len(items),
            "toma": TomaFisicaDetalleSerializer(toma).data
        }, status=status.HTTP_201_CREATED)


class TomaFisicaListAPIView(APIView):
    """
    GET /api/v1/inventarios/tomas/
    Lista todas las tomas físicas con filtros opcionales.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        queryset = TomaFisica.objects.select_related('almacen', 'usuario').prefetch_related('detalles')

        estado = request.query_params.get('estado')
        tipo = request.query_params.get('tipo')
        almacen_id = request.query_params.get('almacen_id')

        if estado:
            queryset = queryset.filter(estado=estado)
        if tipo:
            queryset = queryset.filter(tipo=tipo)
        if almacen_id:
            queryset = queryset.filter(almacen_id=almacen_id)

        serializer = TomaFisicaListSerializer(queryset.order_by('-fecha_creacion'), many=True)
        return Response(serializer.data)


class TomaFisicaDetalleAPIView(APIView):
    """
    GET /api/v1/inventarios/tomas/<pk>/
    Detalle completo de una toma física.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            toma = TomaFisica.objects.prefetch_related(
                'detalles__producto__unidad_medida',
                'detalles__presentacion'
            ).get(pk=pk)
            serializer = TomaFisicaDetalleSerializer(toma)
            return Response(serializer.data)
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)


class ActualizarConteoAPIView(APIView):
    """
    PUT /api/v1/inventarios/tomas/<pk>/
    Actualiza los conteos físicos de una toma en estado BORRADOR.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def put(self, request, pk):
        try:
            toma = TomaFisica.objects.get(pk=pk)
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)

        if toma.estado != 'BORRADOR':
            return Response({"error": "Solo se pueden editar tomas en estado BORRADOR."}, status=400)

        serializer = ActualizarConteoSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)

        detalles_data = serializer.validated_data['detalles']
        actualizados = 0

        for item in detalles_data:
            detalle_id = item['detalle_id']
            stock_fisico = Decimal(str(item['stock_fisico']))
            observacion = item.get('observacion_linea', '')

            try:
                detalle = DetalleTomaFisica.objects.get(pk=detalle_id, toma_fisica=toma)
                detalle.stock_fisico = stock_fisico
                if observacion:
                    detalle.observacion_linea = observacion
                detalle.save()
                actualizados += 1
            except DetalleTomaFisica.DoesNotExist:
                continue

        toma.calcular_totales()
        toma.save()

        return Response({
            "mensaje": f"{actualizados} líneas actualizadas.",
            "toma": TomaFisicaDetalleSerializer(toma).data
        })


class ProcesarTomaAPIView(APIView):
    """
    POST /api/v1/inventarios/tomas/<pk>/procesar/
    Procesa la toma física: crea ajustes y aplica movimientos de stock.
    """
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    @transaction.atomic
    def post(self, request, pk):
        try:
            toma = TomaFisica.objects.prefetch_related('detalles').get(pk=pk)
            toma.procesar_toma()
            return Response({
                "mensaje": f"Toma física #{toma.id} procesada exitosamente.",
                "toma": TomaFisicaDetalleSerializer(toma).data
            })
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)
        except Exception as e:
            return Response({"error": f"Error al procesar: {str(e)}"}, status=500)


class AnularTomaAPIView(APIView):
    """
    POST /api/v1/inventarios/tomas/<pk>/anular/
    Anula una toma física. Si fue procesada, revierte los movimientos.
    """
    permission_classes = [IsAuthenticated, IsGerenteOrAdmin]

    @transaction.atomic
    def post(self, request, pk):
        try:
            toma = TomaFisica.objects.get(pk=pk)
            toma.anular_toma()
            return Response({
                "mensaje": f"Toma física #{toma.id} anulada exitosamente.",
                "toma": TomaFisicaDetalleSerializer(toma).data
            })
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)
        except ValueError as e:
            return Response({"error": str(e)}, status=400)


class GenerarExcelTomaAPIView(APIView):
    """
    POST /api/v1/inventarios/tomas/<pk>/generar-excel/
    Genera un Excel con la plantilla de la toma para llenar stock_fisico.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def post(self, request, pk):
        try:
            toma = TomaFisica.objects.prefetch_related('detalles__producto__unidad_medida').get(pk=pk)
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)

        if toma.estado != 'BORRADOR':
            return Response({"error": "Solo se pueden generar Excel de tomas en BORRADOR."}, status=400)

        wb = Workbook()
        ws = wb.active
        ws.title = "Toma Física"

        # Encabezados
        headers = ['DETALLE_ID', 'ID_PRODUCTO', 'CÓDIGO', 'PRODUCTO', 'UNIDAD', 'STOCK_TEÓRICO', 'STOCK_FÍSICO', 'OBSERVACIÓN']
        ws.append(headers)

        header_fill = PatternFill(start_color='2C3E50', end_color='2C3E50', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')

        # Filas
        for detalle in toma.detalles.all():
            ws.append([
                detalle.id,
                detalle.producto.id,
                detalle.producto.codigo_base,
                detalle.producto.nombre,
                detalle.producto.unidad_medida.sigla if detalle.producto.unidad_medida else 'und',
                float(detalle.stock_teorico),
                None,  # STOCK_FÍSICO editable
                ''
            ])

        # Anchos
        ws.column_dimensions['A'].width = 12
        ws.column_dimensions['B'].width = 12
        ws.column_dimensions['C'].width = 15
        ws.column_dimensions['D'].width = 40
        ws.column_dimensions['E'].width = 10
        ws.column_dimensions['F'].width = 15
        ws.column_dimensions['G'].width = 15
        ws.column_dimensions['H'].width = 25

        # Proteger columnas fijas
        for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
            for idx in [0, 1, 2, 3, 4, 5]:  # A-F protegidas
                row[idx].protection = Protection(locked=True)
            row[6].protection = Protection(locked=False)  # G editable
            row[7].protection = Protection(locked=False)  # H editable

        ws.protection.sheet = True

        fecha_str = timezone.now().strftime('%Y%m%d_%H%M')
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename=toma_fisica_{toma.id}_{fecha_str}.xlsx'
        wb.save(response)
        return response


class ImportarExcelTomaAPIView(APIView):
    """
    POST /api/v1/inventarios/tomas/<pk>/importar-excel/
    Recibe un archivo .xlsx y actualiza los conteos de la toma.
    Form-data: archivo=<file>
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    @transaction.atomic
    def post(self, request, pk):
        try:
            toma = TomaFisica.objects.get(pk=pk)
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)

        if toma.estado != 'BORRADOR':
            return Response({"error": "Solo se pueden importar Excel en tomas BORRADOR."}, status=400)

        archivo = request.FILES.get('archivo')
        if not archivo:
            return Response({"error": "Debes subir un archivo .xlsx"}, status=400)

        try:
            wb = load_workbook(filename=io.BytesIO(archivo.read()), data_only=True)
        except Exception as e:
            return Response({"error": f"No se pudo leer el archivo: {str(e)}"}, status=400)

        ws = wb['Toma Física'] if 'Toma Física' in wb.sheetnames else wb.active

        actualizados = 0
        no_encontrados = []

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            try:
                if not row or not row[0]:
                    continue

                detalle_id = int(row[0])
                stock_fisico_raw = row[6]
                observacion = str(row[7] or '').strip()

                if stock_fisico_raw is None or stock_fisico_raw == '':
                    continue

                stock_fisico = Decimal(str(stock_fisico_raw))

                try:
                    detalle = DetalleTomaFisica.objects.get(pk=detalle_id, toma_fisica=toma)
                    detalle.stock_fisico = stock_fisico
                    if observacion:
                        detalle.observacion_linea = observacion
                    detalle.save()
                    actualizados += 1
                except DetalleTomaFisica.DoesNotExist:
                    no_encontrados.append(str(detalle_id))

            except Exception as e:
                logger.warning("Error procesando fila %s: %s", row_idx, e)
                continue

        toma.calcular_totales()
        toma.save()

        return Response({
            "mensaje": f"{actualizados} conteos importados exitosamente.",
            "no_encontrados": no_encontrados,
            "toma": TomaFisicaDetalleSerializer(toma).data
        })


class AjusteInventarioListAPIView(APIView):
    """
    GET /api/v1/inventarios/ajustes/
    Lista todos los ajustes de inventario históricos.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        ajustes = AjusteInventario.objects.select_related('almacen', 'usuario', 'toma_fisica').prefetch_related('detalles')
        serializer = AjusteInventarioSerializer(ajustes.order_by('-fecha'), many=True)
        return Response(serializer.data)


class AjusteInventarioDetalleAPIView(APIView):
    """
    GET /api/v1/inventarios/ajustes/<pk>/
    Detalle de un ajuste específico.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            ajuste = AjusteInventario.objects.prefetch_related('detalles__producto').get(pk=pk)
            serializer = AjusteInventarioSerializer(ajuste)
            return Response(serializer.data)
        except AjusteInventario.DoesNotExist:
            return Response({"error": "Ajuste no encontrado."}, status=404)


class InformeTomaAPIView(APIView):
    """
    GET /api/v1/inventarios/tomas/<pk>/informe/
    Genera el informe completo de faltantes y sobrantes.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            toma = TomaFisica.objects.prefetch_related('detalles__producto__unidad_medida').get(pk=pk)
        except TomaFisica.DoesNotExist:
            return Response({"error": "Toma física no encontrada."}, status=404)

        detalles = toma.detalles.all()

        faltantes = []
        sobrantes = []
        cuadrados = []

        for d in detalles:
            item = {
                "producto_id": d.producto.id,
                "codigo": d.producto.codigo_base,
                "nombre": d.producto.nombre,
                "unidad": d.producto.unidad_medida.sigla if d.producto.unidad_medida else 'und',
                "stock_teorico": float(d.stock_teorico),
                "stock_fisico": float(d.stock_fisico),
                "diferencia": float(d.diferencia),
                "costo_unitario": float(d.costo_unitario_snapshot),
                "valor_diferencia_usd": float(d.subtotal_diferencia),
                "observacion": d.observacion_linea
            }

            if d.diferencia < 0:
                faltantes.append(item)
            elif d.diferencia > 0:
                sobrantes.append(item)
            else:
                cuadrados.append(item)

        valor_faltantes = sum(abs(d.subtotal_diferencia) for d in detalles if d.diferencia < 0)
        valor_sobrantes = sum(abs(d.subtotal_diferencia) for d in detalles if d.diferencia > 0)
        return Response({
            "toma_id": toma.id,
            "almacen": toma.almacen.nombre,
            "tipo": toma.get_tipo_display(),
            "estado": toma.get_estado_display(),
            "fecha_creacion": toma.fecha_creacion,
            "fecha_cierre": toma.fecha_cierre,
            "resumen": {
                "total_lineas": len(detalles),
                "faltantes": len(faltantes),
                "sobrantes": len(sobrantes),
                "cuadrados": len(cuadrados),
                "valor_faltantes_usd": float(valor_faltantes),
                "valor_sobrantes_usd": float(valor_sobrantes),
                "valor_neto_usd": float(valor_sobrantes - valor_faltantes)
            },
            "faltantes": faltantes,
            "sobrantes": sobrantes,
            "cuadrados": cuadrados
        })


# ==============================================================================
# CIERRE DE CAJA (FASE 1B)
# ==============================================================================

class CierrePreviewAPIView(APIView):
    """
    GET /api/v1/caja/cierre/preview/
    Devuelve TODOS los cálculos del turno ANTES de cerrar: desglose por método ×
    moneda, efectivo esperado (USD/BS), vueltos, egresos, crédito generado,
    diferencia cambiaria y advertencias. El cajero declara con información.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        sesion = SesionCaja.objects.filter(usuario=request.user, estado='ABIERTA').first()
        if not sesion:
            return Response({"error": "No tienes una caja abierta."}, status=status.HTTP_404_NOT_FOUND)
        return Response(cierre_service.calcular_preview(sesion), status=status.HTTP_200_OK)


class CierreCajaAPIView(APIView):
    """
    POST /api/v1/caja/cierre/
    Cierra la sesión y crea la foto inmutable (CierreCaja + CierrePorMetodoPago).
    Body:
      - declarado_efectivo_principal  (requerido, USD contado en gaveta)
      - declarado_efectivo_secundaria (requerido, BS contado en gaveta)
      - declarado_por_metodo          (opcional/legado: se guarda en el snapshot,
                                       pero el efectivo se deriva del conteo global)
      - observacion, firma_cajero     (opcionales)
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def post(self, request):
        # Ambos conteos deben venir explícitos (0.00 es válido) para que un
        # campo olvidado no se interprete como "gaveta vacía" y cierre a ciegas.
        if (
            'declarado_efectivo_principal' not in request.data
            or 'declarado_efectivo_secundaria' not in request.data
            or request.data.get('declarado_efectivo_principal') in (None, '')
            or request.data.get('declarado_efectivo_secundaria') in (None, '')
        ):
            return Response(
                {"error": "Debes indicar el conteo físico de USD y BS (puede ser 0.00)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            declarado_p = Decimal(str(request.data.get('declarado_efectivo_principal')))
            declarado_s = Decimal(str(request.data.get('declarado_efectivo_secundaria')))
        except Exception:
            return Response({"error": "Los montos declarados deben ser numéricos."},
                            status=status.HTTP_400_BAD_REQUEST)

        if declarado_p < 0 or declarado_s < 0:
            return Response({"error": "El conteo físico no puede ser negativo."},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                sesion = (
                    SesionCaja.objects.select_for_update()
                    .filter(usuario=request.user, estado='ABIERTA')
                    .first()
                )
                if not sesion:
                    return Response({"error": "No tienes una caja abierta para cerrar."},
                                    status=status.HTTP_400_BAD_REQUEST)

                cierre = cierre_service.crear_cierre(
                    sesion,
                    request.user,
                    declarado_efectivo_principal=declarado_p,
                    declarado_efectivo_secundaria=declarado_s,
                    declarado_por_metodo=request.data.get('declarado_por_metodo'),
                    observacion=str(request.data.get('observacion', '') or ''),
                    firma_cajero=str(request.data.get('firma_cajero', '') or ''),
                )
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Error al crear el cierre de caja")
            return Response(
                {"error": "No se pudo registrar el cierre. El turno sigue abierto."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        data = CierreCajaSerializer(cierre).data
        return Response({
            "mensaje": "Cierre de caja registrado exitosamente.",
            "cierre_id": cierre.id,
            "descuadre_principal": float(cierre.descuadre_principal),
            "descuadre_secundaria": float(cierre.descuadre_secundaria),
            "descuadre_total_principal": float(cierre.descuadre_total_principal),
            "requiere_revision": cierre.requiere_revision,
            # El frontend arma ticket y reporte desde el cierre GUARDADO.
            "por_metodo": data["por_metodo"],
            "cierre": data,
            "snapshot": cierre.snapshot_json,
        }, status=status.HTTP_201_CREATED)


class CierreCajaListAPIView(APIView):
    """
    GET /api/v1/caja/cierres/?desde=YYYY-MM-DD&hasta=YYYY-MM-DD&usuario=xxx
    Lista de cierres históricos con filtros.
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request):
        cierres = (
            CierreCaja.objects
            .select_related('sesion__usuario', 'usuario_cierre')
            .prefetch_related('por_metodo__metodo')
            .order_by('-fecha_cierre')
        )

        desde = request.query_params.get('desde')
        hasta = request.query_params.get('hasta')
        usuario = request.query_params.get('usuario')

        try:
            if desde:
                cierres = cierres.filter(fecha_cierre__date__gte=datetime.strptime(desde, '%Y-%m-%d').date())
            if hasta:
                cierres = cierres.filter(fecha_cierre__date__lte=datetime.strptime(hasta, '%Y-%m-%d').date())
        except ValueError:
            return Response({"error": "Fechas inválidas. Usa el formato YYYY-MM-DD."},
                            status=status.HTTP_400_BAD_REQUEST)
        if usuario:
            cierres = cierres.filter(sesion__usuario__username=usuario)

        serializer = CierreCajaSerializer(cierres[:200], many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class CierreCajaDetalleAPIView(APIView):
    """
    GET /api/v1/caja/cierre/<id>/
    Detalle completo de un cierre histórico: totales, por método y snapshot
    (detalle forense del turno).
    """
    permission_classes = [IsAuthenticated, IsCajeroOrSuperior]

    def get(self, request, pk):
        try:
            cierre = (
                CierreCaja.objects
                .select_related('sesion__usuario', 'usuario_cierre')
                .prefetch_related('por_metodo__metodo')
                .get(pk=pk)
            )
        except CierreCaja.DoesNotExist:
            return Response({"error": "Cierre no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        data = CierreCajaSerializer(cierre).data
        data['snapshot'] = cierre.snapshot_json
        return Response(data, status=status.HTTP_200_OK)
