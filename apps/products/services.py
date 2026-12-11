"""
Services pour l'importation et l'exportation de produits via Excel.
"""
import hashlib
import io
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Tuple, Optional, Any

from django.db import transaction
from django.utils.text import slugify
from rest_framework.exceptions import ValidationError

from apps.products.pricing import ProductPricingService
from apps.subscriptions.services import SubscriptionService
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .models import Product, Category, Brand, Unit


# Signature secrète pour valider l'authenticité du template
TEMPLATE_SIGNATURE = "VF-IMPORT-2026-SECURE"
# 1.2: signature globale (sans organization.id) pour que le même fichier reste valide entre orgs / environnements.
# 1.3: prix d'achat au conditionnement, mode de vente explicite, en-têtes de prix
#      qui disent gros ou détail.
TEMPLATE_VERSION = "1.3"


class ProductRowError(Exception):
    """
    Erreurs de contenu d'une ligne, regroupées.

    Le marchand corrige son fichier une fois : lui livrer les reproches un par
    un le ferait revenir autant de fois qu'il y a de colonnes fautives.
    """

    def __init__(self, messages):
        self.messages = messages if isinstance(messages, list) else [messages]
        super().__init__(" ".join(self.messages))


class ProductExcelService:
    """Service pour la gestion des imports/exports Excel de produits."""

    # Colonnes du template avec leurs configurations.
    # Les quatre prix forment deux paires adjacentes, détail puis gros : le
    # marchand retrouve dans son tableur le regroupement qu'il voit à l'écran.
    COLUMNS = [
        {"key": "name", "header": "Nom du produit *", "width": 35, "required": True},
        {"key": "sku", "header": "Code SKU *", "width": 15, "required": True},
        {"key": "barcode", "header": "Code-barres", "width": 18, "required": False},
        {"key": "category", "header": "Catégorie", "width": 25, "required": False},
        {"key": "subcategory", "header": "Sous-catégorie", "width": 25, "required": False},
        {"key": "brand", "header": "Marque", "width": 15, "required": False},
        {"key": "unit", "header": "Unité de détail", "width": 15, "required": False},
        {"key": "selling_mode", "header": "Mode de vente", "width": 18, "required": False},
        {"key": "packaging_unit", "header": "Unité de gros", "width": 15, "required": False},
        {"key": "units_per_package", "header": "Unités par conditionnement", "width": 24, "required": False},
        {"key": "cost_price", "header": "Prix d'achat (détail)", "width": 18, "required": False},
        {"key": "selling_price", "header": "Prix de vente (détail) *", "width": 20, "required": True},
        {"key": "package_cost_price", "header": "Prix d'achat (conditionnement)", "width": 26, "required": False},
        {"key": "wholesale_price", "header": "Prix de vente (conditionnement)", "width": 27, "required": False},
        {"key": "tax_rate", "header": "Taux TVA (%)", "width": 12, "required": False},
        {"key": "is_taxable", "header": "Taxable (Oui/Non)", "width": 15, "required": False},
        {"key": "track_inventory", "header": "Suivi stock (Oui/Non)", "width": 18, "required": False},
        {"key": "has_expiry_date", "header": "Périssable (Oui/Non)", "width": 18, "required": False},
        {"key": "min_stock_level", "header": "Stock minimum", "width": 14, "required": False},
        {"key": "short_description", "header": "Description", "width": 40, "required": False},
    ]

    # Dispositions des versions précédentes, **figées à jamais** : un marchand
    # peut avoir téléchargé son modèle il y a des mois et le remplir aujourd'hui.
    # Recopiées littéralement, elles ne doivent jamais être régénérées depuis
    # COLUMNS, sinon la compatibilité disparaîtrait au premier renommage.
    LEGACY_LAYOUTS = {
        "1.2": [
            ("name", "Nom du produit *"),
            ("sku", "Code SKU *"),
            ("barcode", "Code-barres"),
            ("category", "Catégorie"),
            ("subcategory", "Sous-catégorie"),
            ("brand", "Marque"),
            ("unit", "Unité"),
            ("packaging_unit", "Unité de gros"),
            ("units_per_package", "Unités par conditionnement"),
            ("cost_price", "Prix d'achat"),
            ("selling_price", "Prix de vente *"),
            ("wholesale_price", "Prix de gros / du conditionnement"),
            ("tax_rate", "Taux TVA (%)"),
            ("is_taxable", "Taxable (Oui/Non)"),
            ("track_inventory", "Suivi stock (Oui/Non)"),
            ("has_expiry_date", "Périssable (Oui/Non)"),
            ("min_stock_level", "Stock minimum"),
            ("short_description", "Description"),
        ],
    }

    # Libellés acceptés dans la colonne « Mode de vente ». Tolérants : le
    # marchand écrit dans ses mots, pas dans ceux de la base.
    SELLING_MODE_ALIASES = {
        "detail": Product.SellingMode.RETAIL_ONLY,
        "au detail": Product.SellingMode.RETAIL_ONLY,
        "detail seul": Product.SellingMode.RETAIL_ONLY,
        "vente au detail": Product.SellingMode.RETAIL_ONLY,
        "retail": Product.SellingMode.RETAIL_ONLY,
        "retail_only": Product.SellingMode.RETAIL_ONLY,
        "gros": Product.SellingMode.WHOLESALE_ONLY,
        "en gros": Product.SellingMode.WHOLESALE_ONLY,
        "gros seul": Product.SellingMode.WHOLESALE_ONLY,
        "vente en gros": Product.SellingMode.WHOLESALE_ONLY,
        "wholesale": Product.SellingMode.WHOLESALE_ONLY,
        "wholesale_only": Product.SellingMode.WHOLESALE_ONLY,
        "gros et detail": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "detail et gros": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "en gros et au detail": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "gros et au detail": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "les deux": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "mixte": Product.SellingMode.WHOLESALE_AND_RETAIL,
        "wholesale_and_retail": Product.SellingMode.WHOLESALE_AND_RETAIL,
    }

    SELLING_MODE_CHOICES_LABEL = "Détail, Gros, Gros et détail"

    # Libellés écrits à l'export. Volontairement pris parmi les alias acceptés à
    # l'import : un fichier exporté doit pouvoir être réimporté tel quel.
    SELLING_MODE_EXPORT_LABELS = {
        Product.SellingMode.RETAIL_ONLY: "Détail",
        Product.SellingMode.WHOLESALE_ONLY: "Gros",
        Product.SellingMode.WHOLESALE_AND_RETAIL: "Gros et détail",
    }

    @classmethod
    def generate_template(cls, organization) -> io.BytesIO:
        """
        Génère un fichier Excel template pour l'importation de produits.
        Le template contient une signature cachée pour validation.
        """
        wb = Workbook()
        
        # =====================================================================
        # FEUILLE 1 : GUIDE DE REMPLISSAGE
        # =====================================================================
        guide_sheet = wb.active
        guide_sheet.title = "📖 Guide"
        
        # Styles pour le guide
        title_font = Font(bold=True, size=16, color="F97316")
        section_font = Font(bold=True, size=12, color="1F2937")
        text_font = Font(size=11, color="374151")
        example_font = Font(size=10, color="6B7280", italic=True)
        warning_font = Font(bold=True, size=11, color="DC2626")
        success_font = Font(bold=True, size=11, color="059669")
        
        guide_sheet.column_dimensions['A'].width = 80
        
        row = 1
        
        # Titre principal
        guide_sheet.cell(row=row, column=1, value="📋 GUIDE D'IMPORTATION DES PRODUITS").font = title_font
        row += 2
        
        # Introduction
        guide_sheet.cell(row=row, column=1, value="Ce fichier vous permet d'importer vos produits en masse dans Vente Facile.").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Suivez attentivement les instructions ci-dessous pour éviter les erreurs.").font = text_font
        row += 2
        
        # Section 1 : Feuilles du fichier
        guide_sheet.cell(row=row, column=1, value="📑 STRUCTURE DU FICHIER").font = section_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• 📖 Guide : Cette feuille d'instructions (vous pouvez la consulter à tout moment)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• 📦 Produits : Feuille principale où vous saisissez vos produits").font = text_font
        row += 2
        
        # Section 2 : Colonnes obligatoires
        guide_sheet.cell(row=row, column=1, value="⚠️ COLONNES OBLIGATOIRES (marquées d'un *)").font = warning_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Nom du produit * : Le nom complet du produit").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Code SKU * : Code unique d'identification (ex: COCA-33CL, FANTA-50CL)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Prix de vente (détail) * : Prix d'une unité vendue à la pièce").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  → Sauf en mode « Gros », où c'est le prix du conditionnement qui est obligatoire").font = example_font
        row += 2
        
        # Section 3 : Colonnes optionnelles
        guide_sheet.cell(row=row, column=1, value="📝 COLONNES OPTIONNELLES").font = section_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Code-barres : Code-barres EAN/UPC du produit").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Catégorie : Nom de la catégorie principale").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Sous-catégorie : Nom de la sous-catégorie (optionnel)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  → Si renseignée, elle sera créée sous la catégorie de la même ligne").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Marque : Nom de la marque du produit").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Unité de détail : Ce que vous vendez à la pièce (Bouteille, Pièce, Kg, Litre…)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Prix d'achat (détail) : Ce que vous coûte une unité").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Prix d'achat (conditionnement) : Ce que vous coûte un carton entier").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Prix de vente (conditionnement) : Le prix auquel vous vendez le carton entier").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Taux TVA (%) : Pourcentage de TVA (ex: 16 pour 16%)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Taxable : Oui ou Non").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Suivi stock : Oui ou Non (si Oui, le stock sera géré)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Périssable : Oui ou Non (si Oui, les dates d'expiration seront gérées)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Stock minimum : Seuil d'alerte de stock bas").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Description : Description courte du produit").font = text_font
        row += 2
        
        # Section 3 bis : vente en gros et au détail
        guide_sheet.cell(row=row, column=1, value="🏷️ VENDRE EN GROS ET AU DÉTAIL").font = section_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="La colonne « Mode de vente » décide de la forme sous laquelle vous vendez :").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Détail : à la pièce uniquement (c'est le mode par défaut si la colonne est vide)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Gros : par conditionnement entier uniquement").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Gros et détail : les deux, avec un prix pour chacun").font = text_font
        row += 2
        guide_sheet.cell(row=row, column=1, value="Exemple : un carton de 12 bouteilles d'eau, acheté 5 400 le carton,").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="revendu 6 000 le carton ou 550 la bouteille, se saisit ainsi :").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  Mode de vente: Gros et détail | Unité de détail: Bouteille | Unité de gros: Carton").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  Unités par conditionnement: 12 | Prix d'achat (conditionnement): 5400").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  Prix de vente (conditionnement): 6000 | Prix de vente (détail): 550").font = example_font
        row += 2
        guide_sheet.cell(row=row, column=1, value="⚠️ En mode Gros ou Gros et détail, ces quatre colonnes sont obligatoires :").font = warning_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="unité de détail, unité de gros, unités par conditionnement (au moins 2) et").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="prix de vente du conditionnement. Sinon la ligne est REJETÉE et vous êtes prévenu.").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Le prix d'achat au détail peut rester vide : il se déduit du prix du carton.").font = example_font
        row += 2

        # Section 4 : Création automatique
        guide_sheet.cell(row=row, column=1, value="✨ CRÉATION AUTOMATIQUE DES RÉFÉRENCES").font = success_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Si vous saisissez une catégorie, marque ou unité qui n'existe pas encore,").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="elle sera automatiquement créée lors de l'importation !").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="→ Exemple : Si vous écrivez 'Électronique' comme catégorie et qu'elle n'existe pas,").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  elle sera créée automatiquement avant d'importer le produit.").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  Le même principe s'applique pour les sous-catégories, marques, unités de").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="  détail et unités de gros.").font = example_font
        row += 2
        
        # Section 5 : Règles importantes
        guide_sheet.cell(row=row, column=1, value="🚫 RÈGLES IMPORTANTES").font = warning_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Ne modifiez PAS la ligne d'en-tête (ligne 2 de la feuille Produits)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Ne supprimez PAS la première ligne cachée (signature de validation)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Chaque SKU doit être UNIQUE (pas de doublons)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Chaque code-barres doit être UNIQUE (si renseigné)").font = text_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="• Les prix doivent être des nombres (utilisez le point ou la virgule comme séparateur décimal)").font = text_font
        row += 2
        
        # Section 6 : Exemples
        guide_sheet.cell(row=row, column=1, value="📌 EXEMPLES DE SAISIE").font = section_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Nom: Coca-Cola 33cl | SKU: COCA-33CL | Prix: 500 | Catégorie: Boissons | Sous-catégorie: Sodas").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Nom: Riz Oncle Ben's 1kg | SKU: RIZ-OB-1KG | Prix: 2500 | Catégorie: Alimentation").font = example_font
        row += 1
        guide_sheet.cell(row=row, column=1, value="Nom: Savon Palmolive | SKU: SAV-PALM | Prix: 800 | Marque: Palmolive | Unité: Pièce").font = example_font
        row += 2
        
        guide_sheet.cell(row=row, column=1, value="💡 Astuce : Vous pouvez saisir de nouvelles catégories, sous-catégories, marques et unités; elles seront créées automatiquement.").font = success_font
        
        # =====================================================================
        # FEUILLE 2 : PRODUITS
        # =====================================================================
        ws = wb.create_sheet("📦 Produits")
        
        # Styles
        header_font = Font(bold=True, color="FFFFFF", size=11)
        header_fill = PatternFill(start_color="F97316", end_color="F97316", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )
        
        # En-têtes (ligne 2, ligne 1 réservée pour la signature)
        for col_idx, col_config in enumerate(cls.COLUMNS, start=1):
            cell = ws.cell(row=2, column=col_idx, value=col_config["header"])
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = thin_border
            ws.column_dimensions[get_column_letter(col_idx)].width = col_config["width"]
        
        # Ligne 1 : Signature cachée (texte blanc sur fond blanc, protégée)
        signature_data = cls._generate_signature()
        ws.cell(row=1, column=1, value=signature_data)
        ws.cell(row=1, column=1).font = Font(color="FFFFFF", size=1)
        ws.cell(row=1, column=1).fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        ws.row_dimensions[1].height = 5  # Ligne très petite
        
        # Ajouter des validations de données
        # Oui/Non pour les colonnes booléennes
        yes_no_validation = DataValidation(
            type="list",
            formula1='"Oui,Non"',
            allow_blank=True
        )
        yes_no_validation.error = "Veuillez sélectionner Oui ou Non"
        yes_no_validation.errorTitle = "Valeur invalide"
        
        # Appliquer aux colonnes booléennes
        bool_columns = ["is_taxable", "track_inventory", "has_expiry_date"]
        for col_idx, col_config in enumerate(cls.COLUMNS, start=1):
            if col_config["key"] in bool_columns:
                col_letter = get_column_letter(col_idx)
                yes_no_validation.add(f"{col_letter}3:{col_letter}1000")
        
        ws.add_data_validation(yes_no_validation)

        # Mode de vente : liste déroulante plutôt que saisie libre, pour que le
        # marchand n'ait pas à deviner les libellés acceptés.
        mode_validation = DataValidation(
            type="list",
            formula1='"Détail,Gros,Gros et détail"',
            allow_blank=True
        )
        mode_validation.error = "Choisissez Détail, Gros, ou Gros et détail"
        mode_validation.errorTitle = "Mode de vente invalide"
        for col_idx, col_config in enumerate(cls.COLUMNS, start=1):
            if col_config["key"] == "selling_mode":
                col_letter = get_column_letter(col_idx)
                mode_validation.add(f"{col_letter}3:{col_letter}1000")
        ws.add_data_validation(mode_validation)

        # Ajouter quelques lignes vides formatées pour guider l'utilisateur
        for row in range(3, 13):
            for col_idx in range(1, len(cls.COLUMNS) + 1):
                cell = ws.cell(row=row, column=col_idx, value="")
                cell.border = thin_border
        
        # Figer les en-têtes
        ws.freeze_panes = "A3"
        
        # Sauvegarder dans un buffer
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        
        return buffer
    
    @classmethod
    def _get_categories_with_path(cls, organization) -> List[str]:
        """
        Retourne la liste des catégories avec leur chemin hiérarchique.
        Format: "Parent > Enfant > Sous-enfant"
        """
        categories = Category.objects.filter(
            organization=organization, 
            is_deleted=False
        ).select_related('parent').order_by('parent__name', 'name')
        
        result = []
        
        def get_path(category):
            """Construit le chemin complet d'une catégorie."""
            path_parts = [category.name]
            current = category
            while current.parent:
                path_parts.insert(0, current.parent.name)
                current = current.parent
            return " > ".join(path_parts)
        
        for cat in categories:
            result.append(get_path(cat))
        
        # Trier par chemin
        result.sort()
        return result
    
    @classmethod
    def _generate_signature(cls) -> str:
        """Signature du format de template (identique pour toutes les organisations)."""
        data = f"{TEMPLATE_SIGNATURE}|{TEMPLATE_VERSION}"
        hash_value = hashlib.sha256(data.encode()).hexdigest()[:16]
        return f"VF|{TEMPLATE_VERSION}|{hash_value}"

    @classmethod
    def validate_import_file(cls, file_content: bytes, organization) -> Tuple[bool, str, Optional[Workbook]]:
        """
        Valide un fichier Excel avant l'importation.
        Retourne (is_valid, message, workbook)
        """
        try:
            wb = load_workbook(io.BytesIO(file_content))
        except Exception as e:
            return False, f"Fichier Excel invalide: {str(e)}", None
        
        # Vérifier que la feuille "Produits" existe (avec ou sans emoji)
        products_sheet_name = None
        for sheet_name in wb.sheetnames:
            if "Produits" in sheet_name:
                products_sheet_name = sheet_name
                break
        
        if not products_sheet_name:
            return False, "Feuille 'Produits' introuvable. Utilisez le template officiel.", None
        
        ws = wb[products_sheet_name]

        # En-têtes (ligne 2) : critère principal du format. La disposition
        # courante et celles des versions précédentes sont acceptées.
        if cls._resolve_layout(ws) is None:
            return (
                False,
                "Les en-têtes du fichier ne correspondent à aucun modèle connu. "
                "Téléchargez le nouveau modèle et recopiez-y vos produits.",
                None,
            )

        # Signature (ligne 1) : renforce l'authenticité mais ne bloque pas si les en-têtes sont conformes
        # (ex. template 1.1 lié à une autre organisation, copie entre environnements, Excel qui modifie A1).
        # Ligne 1 (signature) ignorée pour le blocage : les en-têtes exacts garantissent le format attendu.

        return True, "Fichier valide", wb

    @classmethod
    def _resolve_layout(cls, ws) -> Optional[List[str]]:
        """
        Clés de colonnes, dans l'ordre, correspondant aux en-têtes du fichier.

        Retourne ``None`` si la ligne d'en-tête ne correspond à aucune version
        connue du modèle. Un fichier d'une version antérieure produit une liste
        plus courte : les clés apparues depuis sont simplement absentes, et le
        parsing retombe alors sur le comportement de cette version-là.
        """
        def headers_at(count):
            return [ws.cell(row=2, column=i).value for i in range(1, count + 1)]

        current = [col["header"] for col in cls.COLUMNS]
        if headers_at(len(current)) == current:
            return [col["key"] for col in cls.COLUMNS]

        for layout in cls.LEGACY_LAYOUTS.values():
            if headers_at(len(layout)) == [header for _key, header in layout]:
                return [key for key, _header in layout]

        return None

    @classmethod
    def _read_row(cls, ws, row_num: int, layout: List[str]) -> Tuple[Dict[str, Any], bool]:
        """Lit une ligne selon la disposition résolue. Retourne (données, non vide)."""
        row_data = {}
        has_data = False
        for col_idx, key in enumerate(layout, start=1):
            value = ws.cell(row=row_num, column=col_idx).value
            if value is not None and str(value).strip():
                has_data = True
            row_data[key] = value
        return row_data, has_data
    
    @classmethod
    def import_products(cls, file_content: bytes, organization, user, warehouses=()) -> Dict[str, Any]:
        """
        Importe les produits depuis un fichier Excel.
        Retourne un résumé de l'importation.

        `warehouses` : les entrepôts où chaque article créé naît DISPONIBLE, les
        mêmes pour toutes les lignes (choisis dans la boîte d'import, validés
        par la vue). Dans la même transaction que les articles.
        """
        # Valider le fichier
        is_valid, message, wb = cls.validate_import_file(file_content, organization)
        if not is_valid:
            return {
                "success": False,
                "error": message,
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": []
            }
        
        # Trouver la feuille Produits
        products_sheet_name = next((s for s in wb.sheetnames if "Produits" in s), None)
        ws = wb[products_sheet_name]
        
        category_lookup = cls._build_category_lookup(organization)
        brands_map = cls._build_brands_map(organization)
        units_map = cls._build_units_map(organization)
        
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ UN SKU DÉJÀ PRIS NE DIT PAS ENCORE SI LE PRODUIT EST LE MÊME.    │
        # │                                                                  │
        # │ On retient donc, avec chaque SKU, de QUEL produit il est le code.│
        # │ Deux situations que l'ancien code confondait :                   │
        # │                                                                  │
        # │  • même SKU, même produit : le marchand réimporte son fichier.   │
        # │    On ne crée rien - un second exemplaire du même article       │
        # │    fausserait son stock et le ferait apparaître deux fois au     │
        # │    comptoir.                                                     │
        # │                                                                  │
        # │  • même SKU, produit DIFFÉRENT : le code a été réemployé, par    │
        # │    inadvertance ou faute de mieux. Le produit est réel et doit   │
        # │    entrer au catalogue ; c'est son CODE qui est en conflit, pas  │
        # │    lui. On lui en attribue un dérivé, et on le DIT.              │
        # └──────────────────────────────────────────────────────────────────┘
        sku_identities = {
            row['sku']: cls._normalize_key(row['name'])
            for row in Product.objects.filter(
                organization=organization, is_deleted=False
            ).values('sku', 'name')
        }
        existing_barcodes = set(Product.objects.filter(organization=organization, is_deleted=False, barcode__isnull=False).exclude(barcode='').values_list('barcode', flat=True))
        # Slugs déjà attribués dans CE fichier : sans eux, deux produits de même
        # nom recevraient le même slug, la contrainte d'unicité sauterait à la
        # création et tout le lot serait perdu.
        allocated_slugs = set(
            Product.objects.filter(organization=organization, is_deleted=False)
            .values_list('slug', flat=True)
        )
        
        results = {
            "success": True,
            "created": 0,
            "updated": 0,
            "skipped": 0,
            "errors": [],
            # Produits créés sous un code dérivé. Ce n'est ni une erreur ni un
            # succès muet : le fichier du marchand dit « COCA-33 » et la base
            # dira « COCA-33-2 ». Le taire lui ferait chercher un article qu'il
            # ne retrouverait ni à la recherche, ni à la douchette.
            "renamed": [],
        }
        
        products_to_create = []
        row_num = 3  # Données commencent à la ligne 3
        layout = cls._resolve_layout(ws)
        parent_categories, subcategories, brand_values, unit_values = cls._collect_reference_values(ws, layout)
        cls._sync_categories(organization, category_lookup, parent_categories, subcategories)
        cls._sync_brands(organization, brands_map, brand_values)
        cls._sync_units(organization, units_map, unit_values)

        while True:
            row_data, has_data = cls._read_row(ws, row_num, layout)

            if not has_data:
                break  # Fin des données

            # Valider les champs requis
            errors = []

            name = str(row_data.get("name") or "").strip()
            sku = str(row_data.get("sku") or "").strip()

            if not name:
                errors.append("Nom du produit requis")
            if not sku:
                errors.append("Code SKU requis")
            # Le prix de vente au détail est contrôlé dans `_parse_row_data`, qui
            # seul connaît le mode de vente : en gros seul, c'est le prix du
            # conditionnement qui prend le relais.

            # LE CODE-BARRES EST CONTRÔLÉ EN PREMIER, ET IL NE SE DÉRIVE JAMAIS.
            # Il identifie un article dans le monde entier : deux produits ne
            # peuvent pas le partager, et en inventer un ferait imprimer une
            # étiquette qui ne scanne rien. Un conflit de code-barres reste donc
            # un refus, là où un conflit de SKU se répare.
            barcode = str(row_data.get("barcode") or "").strip()
            if barcode and barcode in existing_barcodes:
                errors.append(f"Code-barres '{barcode}' existe déjà")

            # Conflit de SKU : le produit est-il le même, ou seulement son code ?
            sku_attribue = sku
            sku_dorigine = None
            if sku and not errors and sku in sku_identities:
                if sku_identities[sku] == cls._normalize_key(name):
                    # Même code, même nom : c'est le même article.
                    #
                    # `_normalize_key` replie la casse et les espaces, PAS les
                    # accents - c'est l'arbitrage déjà rendu dans ce fichier
                    # (voir `_normalize_label`) : « Café » et « Cafe » sont deux
                    # libellés légitimement distincts. Conséquence assumée ici :
                    # « Café 33cl » face à « Cafe 33cl » passe pour un autre
                    # produit, donc il est CRÉÉ sous un code dérivé et le
                    # rapport le dit. L'erreur inverse - le confondre et ne rien
                    # créer - ferait disparaître un article sans que le marchand
                    # ait de quoi le retrouver.
                    errors.append(f"SKU '{sku}' existe déjà")
                else:
                    sku_dorigine = sku
                    sku_attribue = cls._allocate_unique_sku(sku, sku_identities)
            
            if errors:
                results["errors"].append({
                    "row": row_num,
                    "name": name or f"Ligne {row_num}",
                    "errors": errors
                })
                results["skipped"] += 1
                row_num += 1
                continue
            
            # Préparer le produit
            try:
                product_data = cls._parse_row_data(
                    row_data,
                    category_lookup,
                    brands_map,
                    units_map,
                )
                product_data["organization"] = organization
                product_data["created_by"] = user
                # `_parse_row_data` recopie le SKU du fichier ; c'est ici qu'il
                # cède la place au code dérivé quand le sien était déjà pris par
                # un AUTRE produit.
                product_data["sku"] = sku_attribue
                product_data["slug"] = slugify(name)
                
                # Assurer l'unicité du slug, en base comme dans ce fichier
                base_slug = product_data["slug"]
                counter = 1
                while product_data["slug"] in allocated_slugs:
                    product_data["slug"] = f"{base_slug}-{counter}"
                    counter += 1
                allocated_slugs.add(product_data["slug"])

                products_to_create.append(product_data)
                # Le SKU RETENU rejoint la table d'identités, sans quoi deux
                # lignes du même fichier recevraient le même code dérivé et la
                # contrainte d'unicité ferait tomber tout le lot à la création.
                sku_identities[sku_attribue] = cls._normalize_key(name)
                if barcode:
                    existing_barcodes.add(barcode)

                if sku_dorigine:
                    results["renamed"].append({
                        "row": row_num,
                        "name": name,
                        "requested_sku": sku_dorigine,
                        "assigned_sku": sku_attribue,
                    })

            except ProductRowError as e:
                results["errors"].append({
                    "row": row_num,
                    "name": name,
                    "errors": e.messages
                })
                results["skipped"] += 1
            except Exception as e:
                results["errors"].append({
                    "row": row_num,
                    "name": name,
                    "errors": [str(e)]
                })
                results["skipped"] += 1
            
            row_num += 1
        
        # Créer les produits en transaction
        if products_to_create:
            try:
                SubscriptionService.assert_can_add_products(
                    organization, len(products_to_create)
                )
            except ValidationError as e:
                return {
                    "success": False,
                    "error": e.detail,
                    "created": 0,
                    "updated": 0,
                    "skipped": results["skipped"],
                    "errors": results["errors"],
                }

            try:
                with transaction.atomic():
                    crees = []
                    for product_data in products_to_create:
                        crees.append(Product.objects.create(**product_data).id)
                        results["created"] += 1
                    if crees and warehouses:
                        from apps.inventory.assortiment import rendre_disponible
                        from apps.inventory.models import ProductAvailabilityEvent

                        rendre_disponible(
                            organization, crees, warehouses, user=user,
                            origine=ProductAvailabilityEvent.Origine.IMPORT,
                        )
            except Exception as e:
                results["success"] = False
                results["error"] = f"Erreur lors de la création des produits: {str(e)}"
                results["created"] = 0
        
        return results
    
    @classmethod
    def _normalize_key(cls, value: Any) -> str:
        """Normalise une valeur pour comparaison (minuscule, espaces unifiés)."""
        return " ".join(str(value or "").strip().lower().split())

    @classmethod
    def _normalize_label(cls, value: Any) -> str:
        """
        Comme `_normalize_key`, mais sans les accents.

        Réservée aux libellés d'un vocabulaire fermé (le mode de vente). Replier
        les accents dans `_normalize_key` fusionnerait « Café » et « Cafe »,
        qui sont deux catégories légitimement distinctes.
        """
        text = cls._normalize_key(value)
        decomposed = unicodedata.normalize("NFKD", text)
        return "".join(c for c in decomposed if not unicodedata.combining(c))

    @classmethod
    def _parse_selling_mode(cls, value, *, has_packaging_inputs: bool) -> str:
        """
        Mode de vente saisi par le marchand, dans ses mots.

        Colonne vide (ou absente, pour un fichier d'une version antérieure du
        modèle) : on retombe sur la déduction historique, qui regarde si le
        conditionnement est renseigné.
        """
        label = cls._normalize_label(value)
        if not label:
            return (
                Product.SellingMode.WHOLESALE_AND_RETAIL if has_packaging_inputs
                else Product.SellingMode.RETAIL_ONLY
            )

        mode = cls.SELLING_MODE_ALIASES.get(label)
        if mode is None:
            raise ProductRowError(
                f"Mode de vente non reconnu : « {value} ». "
                f"Valeurs attendues : {cls.SELLING_MODE_CHOICES_LABEL}."
            )
        return mode

    @classmethod
    def _flatten_validation_error(cls, exc: ValidationError) -> List[str]:
        """
        Aplatit une erreur DRF en messages lisibles ligne par ligne.

        Attention : DRF ne normalise pas les valeurs d'un dictionnaire d'erreurs
        en listes. Les itérer sans distinguer découperait un message en autant
        de caractères.
        """
        def as_messages(value):
            if isinstance(value, (list, tuple)):
                return [str(item) for item in value]
            return [str(value)]

        detail = exc.detail
        if isinstance(detail, dict):
            return [
                message
                for value in detail.values()
                for message in as_messages(value)
            ]
        return as_messages(detail)

    @classmethod
    def _allocate_unique_sku(cls, base: str, taken) -> str:
        """
        Code dérivé d'un SKU déjà pris par un AUTRE produit : « COCA-33-2 ».

        Le suffixe est numérique et lisible : le marchand doit reconnaître son
        code d'origine d'un coup d'œil, pour rapprocher la ligne de son fichier
        de la fiche créée. Un identifiant fabriqué de toutes pièces romprait ce
        lien, et c'est précisément ce que le rapport d'import lui demande de
        vérifier.

        ⚠ La base est tronquée AVANT le suffixe, jamais après : un code coupé à
        `max_length` emporterait le « -2 » et rendrait deux articles
        indiscernables, ce que la contrainte d'unicité refuserait ensuite pour
        tout le lot.
        """
        limite = Product._meta.get_field('sku').max_length
        i = 2
        while i < 10000:
            suffixe = f"-{i}"
            candidat = base[: limite - len(suffixe)] + suffixe
            if candidat not in taken:
                return candidat
            i += 1
        # Repli : dix mille homonymes tiennent du fichier corrompu, mais rendre
        # un code déjà pris ferait tomber la création de TOUT le lot.
        digest = hashlib.sha256(f"{base}|{len(taken)}|sku".encode()).hexdigest()[:8].upper()
        return (base[: limite - 9] + "-" + digest)

    @classmethod
    def _allocate_unique_category_slug(cls, organization, parent: Optional[Category], display_name: str) -> str:
        """Slug unique pour une catégorie au sein du même parent (contrainte org + parent + slug)."""
        base = slugify(display_name) or "categorie"
        slug = base
        counter = 1
        qs = Category.objects.filter(organization=organization, is_deleted=False, parent=parent)
        while qs.filter(slug=slug).exists():
            slug = f"{base}-{counter}"
            counter += 1
        return slug

    @classmethod
    def _allocate_unique_brand_slug(cls, organization, display_name: str) -> str:
        base = slugify(display_name) or "marque"
        slug = base
        counter = 1
        qs = Brand.objects.filter(organization=organization, is_deleted=False)
        while qs.filter(slug=slug).exists():
            slug = f"{base}-{counter}"
            counter += 1
        return slug

    @classmethod
    def _allocate_unique_unit_symbol(cls, organization, display_name: str) -> str:
        """
        Symbole unique par organisation (max 10 caractères).
        Évite les collisions du type « 3 premières lettres » identiques entre unités différentes.
        """
        clean = (display_name or "").strip()
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ « PLAQUETTE » DEVENAIT « PLAQUETT », SANS COLLISION À RÉSOUDRE.  │
        # │                                                                  │
        # │ La racine était tronquée à 8 signes pour réserver la place d'un  │
        # │ suffixe, sur une colonne qui en accepte 10 - et le suffixe ne    │
        # │ sert que dans le cas RARE de deux unités homonymes. Tout nom de  │
        # │ 9 ou 10 lettres sortait donc amputé, et ce symbole est ce que le │
        # │ marchand lit dans chaque colonne de stock et sur chaque ticket.  │
        # │                                                                  │
        # │ On prend la place entière d'abord ; on ne raccourcit que quand   │
        # │ un suffixe devient nécessaire.                                   │
        # └──────────────────────────────────────────────────────────────────┘
        root = (slugify(clean) or "u").upper()
        i = 0
        while i < 10000:
            suffix = "" if i == 0 else str(i)
            candidate = root[: 10 - len(suffix)] + suffix
            if not Unit.objects.filter(organization=organization, symbol=candidate).exists():
                return candidate
            i += 1
        digest = hashlib.sha256(f"{organization.id}|{clean}|unit".encode()).hexdigest()[:10].upper()
        return digest[:10]

    @classmethod
    def _clean_text(cls, value: Any) -> str:
        """Nettoie une valeur texte sans changer sa casse."""
        return " ".join(str(value or "").strip().split())

    @classmethod
    def _build_category_lookup(cls, organization) -> Dict[Tuple[Optional[str], str], Category]:
        """Construit un index de catégories par parent et nom normalisé."""
        categories = Category.objects.filter(
            organization=organization,
            is_deleted=False
        ).select_related("parent")
        return {
            (str(cat.parent_id) if cat.parent_id else None, cls._normalize_key(cat.name)): cat
            for cat in categories
        }

    @classmethod
    def _build_brands_map(cls, organization) -> Dict[str, Brand]:
        """Construit un index des marques par nom normalisé."""
        brands = Brand.objects.filter(organization=organization, is_deleted=False)
        return {cls._normalize_key(brand.name): brand for brand in brands}

    @classmethod
    def _build_units_map(cls, organization) -> Dict[str, Unit]:
        """Construit un index des unités par nom normalisé."""
        units = Unit.objects.filter(organization=organization)
        return {cls._normalize_key(unit.name): unit for unit in units}

    @classmethod
    def _collect_reference_values(cls, ws, layout: List[str]):
        """Collecte les référentiels saisis dans les lignes du fichier."""
        parent_categories: Dict[str, str] = {}
        subcategories: Dict[Tuple[str, str], Tuple[str, str]] = {}
        brand_values: Dict[str, str] = {}
        unit_values: Dict[str, str] = {}

        row_num = 3
        while True:
            row_data, has_data = cls._read_row(ws, row_num, layout)

            if not has_data:
                break

            category_name = cls._clean_text(row_data.get("category"))
            subcategory_name = cls._clean_text(row_data.get("subcategory"))
            brand_name = cls._clean_text(row_data.get("brand"))
            unit_name = cls._clean_text(row_data.get("unit"))
            # L'unité de gros est un `Unit` comme un autre : sans cette collecte,
            # un carton inconnu n'était jamais créé et le produit retombait en
            # vente au détail seule, sans le moindre message.
            packaging_unit_name = cls._clean_text(row_data.get("packaging_unit"))

            if category_name and not subcategory_name and ">" in category_name:
                parts = [cls._clean_text(part) for part in category_name.split(">") if cls._clean_text(part)]
                if parts:
                    category_name = parts[0]
                if len(parts) >= 2:
                    subcategory_name = parts[-1]

            if category_name:
                category_key = cls._normalize_key(category_name)
                if category_key:
                    parent_categories.setdefault(category_key, category_name)

                    if subcategory_name:
                        subcategory_key = cls._normalize_key(subcategory_name)
                        if subcategory_key:
                            subcategories.setdefault(
                                (category_key, subcategory_key),
                                (category_name, subcategory_name),
                            )

            if brand_name:
                brand_values.setdefault(cls._normalize_key(brand_name), brand_name)
            if unit_name:
                unit_values.setdefault(cls._normalize_key(unit_name), unit_name)
            if packaging_unit_name:
                unit_values.setdefault(
                    cls._normalize_key(packaging_unit_name), packaging_unit_name
                )

            row_num += 1

        return parent_categories, subcategories, brand_values, unit_values

    @classmethod
    def _sync_categories(cls, organization, category_lookup, parent_categories, subcategories):
        """Crée les catégories/sous-catégories manquantes."""
        for parent_key, display_name in parent_categories.items():
            lookup_key = (None, parent_key)
            if lookup_key not in category_lookup:
                category = Category.objects.create(
                    organization=organization,
                    name=display_name,
                    slug=cls._allocate_unique_category_slug(organization, None, display_name),
                )
                category_lookup[lookup_key] = category

        for (parent_key, child_key), (parent_display, child_display) in subcategories.items():
            parent = category_lookup.get((None, parent_key))
            if not parent:
                parent = Category.objects.create(
                    organization=organization,
                    name=parent_display,
                    slug=cls._allocate_unique_category_slug(organization, None, parent_display),
                )
                category_lookup[(None, parent_key)] = parent

            child_lookup_key = (str(parent.id), child_key)
            if child_lookup_key not in category_lookup:
                child = Category.objects.create(
                    organization=organization,
                    name=child_display,
                    slug=cls._allocate_unique_category_slug(organization, parent, child_display),
                    parent=parent,
                )
                category_lookup[child_lookup_key] = child

    @classmethod
    def _sync_brands(cls, organization, brands_map, brand_values):
        """Crée les marques manquantes."""
        for normalized_name, display_name in brand_values.items():
            if normalized_name and normalized_name not in brands_map:
                brand = Brand.objects.create(
                    organization=organization,
                    name=display_name,
                    slug=cls._allocate_unique_brand_slug(organization, display_name),
                )
                brands_map[normalized_name] = brand

    @classmethod
    def _sync_units(cls, organization, units_map, unit_values):
        """Crée les unités manquantes."""
        for normalized_name, display_name in unit_values.items():
            if normalized_name and normalized_name not in units_map:
                unit = Unit.objects.create(
                    organization=organization,
                    name=display_name,
                    symbol=cls._allocate_unique_unit_symbol(organization, display_name),
                )
                units_map[normalized_name] = unit
    
    @classmethod
    def _parse_row_data(
        cls,
        row_data: Dict,
        category_lookup: Dict[Tuple[Optional[str], str], Category],
        brands_map: Dict[str, Brand],
        units_map: Dict[str, Unit],
    ) -> Dict:
        """Parse les données d'une ligne Excel en données de produit."""
        
        def parse_decimal(value, default=Decimal("0.00")):
            if value is None:
                return default
            try:
                return Decimal(str(value).replace(",", ".").strip())
            except (InvalidOperation, ValueError):
                return default

        def parse_price(value, label):
            """
            Prix optionnel : ``None`` si vide, erreur si illisible.

            `parse_decimal` retombe silencieusement sur 0 : « 6 000 FC » saisi
            dans une colonne de prix devenait un prix nul sans un mot, et le
            produit partait en vente à perte.
            """
            if value is None or str(value).strip() == "":
                return None
            text = str(value).replace(",", ".").strip()
            try:
                return Decimal(text)
            except (InvalidOperation, ValueError):
                raise ProductRowError(
                    f"{label} illisible : « {value} ». Saisissez un nombre, "
                    f"sans devise ni espace."
                )

        def parse_bool(value, default=True):
            if value is None:
                return default
            str_val = str(value).lower().strip()
            if str_val in ("oui", "yes", "1", "true", "vrai"):
                return True
            if str_val in ("non", "no", "0", "false", "faux"):
                return False
            return default
        
        def parse_int(value, default=0):
            if value is None:
                return default
            try:
                return int(float(str(value).strip()))
            except (ValueError, TypeError):
                return default

        def parse_seuil(value, label):
            """
            Seuil de stock : décimal, et un refus NOMMÉ plutôt qu'une troncature.

            ┌──────────────────────────────────────────────────────────────────┐
            │ `parse_int` ÉCRASAIT 0,5 EN 0, SANS UN MOT.                      │
            │                                                                  │
            │ `int(float("0.5"))` vaut 0 : un marchand qui importait son        │
            │ catalogue avec « Stock minimum : 0,5 » croyait avoir réglé une    │
            │ alerte qui ne se déclencherait JAMAIS, et aucune ligne du rapport │
            │ d'import ne le signalait. Une donnée perdue en silence est pire   │
            │ qu'un refus : c'est la leçon que `parse_price` porte déjà juste   │
            │ au-dessus.                                                       │
            │                                                                  │
            │ La colonne est désormais un `DecimalField(15, 3)` : la décimale   │
            │ est ACCEPTÉE. Ce qui reste refusé, c'est l'illisible et le        │
            │ négatif, parce que `parse_decimal` les ramènerait tous deux à     │
            │ zéro en silence - et un zéro veut dire « pas d'alerte ».          │
            └──────────────────────────────────────────────────────────────────┘
            """
            if value is None or str(value).strip() == "":
                return Decimal("0.000")
            text = str(value).replace(",", ".").strip()
            try:
                nombre = Decimal(text)
            except (InvalidOperation, ValueError):
                raise ProductRowError(
                    f"{label} illisible : « {value} ». Saisissez un nombre, "
                    f"sans unité ni espace."
                )
            if nombre < 0:
                raise ProductRowError(f"{label} ne peut pas être négatif : « {value} ».")
            return nombre.quantize(Decimal("0.001"))
        
        category_input = cls._clean_text(row_data.get("category"))
        subcategory_input = cls._clean_text(row_data.get("subcategory"))
        brand_input = cls._clean_text(row_data.get("brand"))
        unit_input = cls._clean_text(row_data.get("unit"))

        # Compatibilité descendante: autoriser "Parent > Enfant" saisi dans Catégorie.
        if category_input and not subcategory_input and ">" in category_input:
            parts = [cls._clean_text(part) for part in category_input.split(">") if cls._clean_text(part)]
            if parts:
                category_input = parts[0]
            if len(parts) >= 2:
                subcategory_input = parts[-1]

        category = None
        if category_input:
            parent_key = cls._normalize_key(category_input)
            parent_category = category_lookup.get((None, parent_key))
            category = parent_category
            if parent_category and subcategory_input:
                child_key = cls._normalize_key(subcategory_input)
                category = category_lookup.get((str(parent_category.id), child_key), parent_category)

        brand = brands_map.get(cls._normalize_key(brand_input)) if brand_input else None
        unit = units_map.get(cls._normalize_key(unit_input)) if unit_input else None

        packaging_unit_input = cls._clean_text(row_data.get("packaging_unit"))
        packaging_unit = (
            units_map.get(cls._normalize_key(packaging_unit_input))
            if packaging_unit_input else None
        )
        units_per_package = parse_int(row_data.get("units_per_package"), 0)

        cost_price = parse_price(row_data.get("cost_price"), "Prix d'achat (détail)")
        selling_price = parse_price(row_data.get("selling_price"), "Prix de vente (détail)")
        package_cost_price = parse_price(
            row_data.get("package_cost_price"), "Prix d'achat (conditionnement)"
        )
        wholesale_price = parse_price(
            row_data.get("wholesale_price"), "Prix de vente (conditionnement)"
        ) or None

        # Le mode de vente est saisi. Une colonne vide, ou un fichier d'une
        # version antérieure du modèle où la colonne n'existe pas, retombe sur
        # la déduction d'avant.
        selling_mode = cls._parse_selling_mode(
            row_data.get("selling_mode"),
            has_packaging_inputs=bool(
                packaging_unit_input and units_per_package >= 2 and wholesale_price
            ),
        )
        is_packaged = selling_mode != Product.SellingMode.RETAIL_ONLY

        errors = []
        if is_packaged:
            # Plus de dégradation silencieuse en vente au détail : une ligne
            # incomplète est rejetée, avec la liste de ce qui manque. Sans ce
            # contrôle, la contrainte de base ferait échouer tout le lot.
            if not unit:
                errors.append(
                    "Unité de détail manquante : indiquez la bouteille, la pièce "
                    "ou le sachet."
                )
            if not packaging_unit:
                errors.append(
                    "Unité de gros manquante : indiquez le carton, le paquet ou "
                    "le casier."
                )
            if units_per_package < 2:
                errors.append(
                    "Unités par conditionnement invalide : indiquez au moins 2."
                )
            if not wholesale_price:
                errors.append(
                    "Prix de vente (conditionnement) manquant pour un produit "
                    "vendu en gros."
                )
        if (
            selling_mode != Product.SellingMode.WHOLESALE_ONLY
            and selling_price is None
        ):
            errors.append("Prix de vente (détail) requis")
        if errors:
            raise ProductRowError(errors)

        # Mêmes règles de prix que la fiche produit et que l'approvisionnement :
        # le prix unitaire se déduit du prix au conditionnement, et un prix de
        # vente inférieur au prix d'achat est refusé.
        try:
            prices = ProductPricingService.resolve_and_validate(
                selling_mode=selling_mode,
                units_per_package=units_per_package,
                cost_price=cost_price,
                package_cost_price=package_cost_price,
                selling_price=selling_price,
                wholesale_price=wholesale_price,
                require_wholesale=False,
            )
        except ValidationError as exc:
            raise ProductRowError(cls._flatten_validation_error(exc))

        return {
            "name": str(row_data.get("name") or "").strip(),
            "sku": str(row_data.get("sku") or "").strip(),
            "barcode": str(row_data.get("barcode") or "").strip(),
            "category": category,
            "brand": brand,
            "unit": unit,
            "selling_mode": selling_mode,
            "packaging_unit": packaging_unit if is_packaged else None,
            "units_per_package": units_per_package if is_packaged else None,
            "cost_price": prices.get("cost_price") or Decimal("0.00"),
            "selling_price": prices.get("selling_price") or Decimal("0.00"),
            "package_cost_price": prices.get("package_cost_price") if is_packaged else None,
            "wholesale_price": wholesale_price,
            "tax_rate": parse_decimal(row_data.get("tax_rate")),
            "is_taxable": parse_bool(row_data.get("is_taxable"), True),
            "track_inventory": parse_bool(row_data.get("track_inventory"), True),
            "has_expiry_date": parse_bool(row_data.get("has_expiry_date"), False),
            "min_stock_level": parse_seuil(row_data.get("min_stock_level"), "Stock minimum"),
            "short_description": str(row_data.get("short_description") or "").strip(),
            "is_active": True,
        }
    
    # ---------------------------------------------------------------------
    # EXPORT
    # ---------------------------------------------------------------------

    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ LE CATALOGUE NE DESSINE PLUS SON PROPRE DOCUMENT.                    │
    # │                                                                      │
    # │ `EXPORT_COLUMNS`, `_export_queryset`, `export_excel` et `export_pdf` │
    # │ vivaient ici : un `Workbook` openpyxl et un `SimpleDocTemplate`      │
    # │ reportlab montés à la main, avec leurs styles et leur bandeau, servis │
    # │ par deux endpoints qui ignoraient les filtres de l'écran.            │
    # │                                                                      │
    # │ La description vit dans `apps/products/reports.py` et le rendu dans  │
    # │ `apps/core/exports.py`, comme tous les autres rapports du produit.   │
    # │ Ce qui RESTE ici est `_product_export_row`, qui sait lire un produit │
    # │ et son stock : c'est du vocabulaire de catalogue, pas de mise en     │
    # │ page, et la description l'appelle.                                    │
    # └──────────────────────────────────────────────────────────────────────┘


    @classmethod
    def _product_export_row(cls, product: Product) -> Dict[str, Any]:
        from apps.inventory.packaging import PackagingService

        stocks = list(product.stocks.all())
        total_stock = sum((s.quantity or Decimal("0") for s in stocks), Decimal("0"))
        # Les deux compteurs sont cumulés TELS QUELS d'un entrepôt à l'autre :
        # dériver les contenants du total reviendrait à rescoller en casiers des
        # bouteilles isolées éparpillées sur trois dépôts.
        total_packages = sum(
            (s.package_quantity or Decimal("0") for s in stocks), Decimal("0")
        )
        total_loose = sum((s.loose_quantity or Decimal("0") for s in stocks), Decimal("0"))
        return {
            "name": product.name or "",
            "sku": product.sku or "",
            "barcode": product.barcode or "",
            "category": product.category.name if product.category_id else "",
            "brand": product.brand.name if product.brand_id else "",
            "unit": product.unit.name if product.unit_id else "",
            "selling_mode": cls.SELLING_MODE_EXPORT_LABELS.get(
                product.selling_mode, ""
            ),
            "packaging_unit": (
                product.packaging_unit.name if product.packaging_unit_id else ""
            ),
            "units_per_package": product.units_per_package or "",
            "cost_price": product.cost_price or Decimal("0.00"),
            "selling_price": product.selling_price or Decimal("0.00"),
            "package_cost_price": product.package_cost_price or "",
            "wholesale_price": product.wholesale_price or "",
            "tax_rate": product.tax_rate or Decimal("0.00"),
            "stock_quantity": total_stock if product.track_inventory else "",
            # Stock dans les mots du marchand : « 12 cartons + 3 bouteilles »
            # plutôt que « 147 », qui ne lui dit pas s'il peut servir une
            # commande en gros.
            "stock_display": (
                (
                    PackagingService.format_split(product, total_packages, total_loose)
                    if PackagingService.factor(product) is not None
                    else PackagingService.format_quantity(product, total_stock)
                )
                if product.track_inventory else ""
            ),
            "min_stock_level": product.min_stock_level or 0,
            "is_active": "Oui" if product.is_active else "Non",
        }

    @classmethod
    def check_duplicate(cls, organization, sku: str = None, barcode: str = None, exclude_id=None) -> Dict[str, Any]:
        """
        Vérifie si un produit avec le même SKU ou code-barres existe déjà.
        Utilisé pour la création normale de produit aussi.
        """
        duplicates = {"sku": None, "barcode": None}
        
        if sku:
            sku_query = Product.objects.filter(organization=organization, sku=sku, is_deleted=False)
            if exclude_id:
                sku_query = sku_query.exclude(id=exclude_id)
            existing = sku_query.first()
            if existing:
                duplicates["sku"] = {"id": str(existing.id), "name": existing.name}
        
        if barcode and barcode.strip():
            barcode_query = Product.objects.filter(organization=organization, barcode=barcode, is_deleted=False)
            if exclude_id:
                barcode_query = barcode_query.exclude(id=exclude_id)
            existing = barcode_query.first()
            if existing:
                duplicates["barcode"] = {"id": str(existing.id), "name": existing.name}
        
        return duplicates


# ---------------------------------------------------------------------------
# CRÉATION D'UN ARTICLE : le corps partagé par la vue et par le journal.
# ---------------------------------------------------------------------------


@transaction.atomic
def create_product(serializer, *, organization, user, local_id=None, origine=None):
    """
    Enregistre un article, plafond d'abonnement compris.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LE PLAFOND DU PLAN VIVAIT DANS `perform_create`, DONC HORS DU JOURNAL.  │
    │                                                                          │
    │ `assert_can_add_products` refuse le cinq-centunième article d'une        │
    │ formule qui en autorise cinq cents. Le terminal, lui, en créait autant   │
    │ qu'il voulait : le plafond n'était opposé qu'au back-office, et le       │
    │ contourner tenait à ouvrir l'application sur son téléphone.              │
    │                                                                          │
    │ Le terminal ne peut PAS l'annoncer d'avance : `subscriptions` n'est pas  │
    │ au manifeste de tirage, et c'est un arbitrage délibéré du lot 11 - un    │
    │ abonnement est une relation avec l'éditeur, pas une donnée de comptoir.  │
    │ Le refus arrive donc à la poussée, en quarantaine, avec son message.     │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    from guardian.shortcuts import assign_perm

    from apps.subscriptions.services import SubscriptionService

    SubscriptionService.assert_can_add_products(organization, 1)

    champs = {'organization': organization}
    if hasattr(serializer.Meta.model, 'created_by'):
        champs['created_by'] = user
    if local_id:
        champs['id'] = local_id

    # L'assortiment initial, dans le même `atomic` que l'article : un article
    # créé sans entrepôt n'apparaîtrait sur aucun écran, pas même le sien.
    entrepots = serializer.validated_data.pop('warehouses', None)
    instance = serializer.save(**champs)
    if entrepots:
        from apps.inventory.assortiment import rendre_disponible
        from apps.inventory.models import ProductAvailabilityEvent

        rendre_disponible(
            organization, [instance.id], entrepots, user=user,
            origine=origine or ProductAvailabilityEvent.Origine.CREATION,
        )
    nom = instance._meta.model_name
    for perm in (f'view_{nom}', f'change_{nom}', f'delete_{nom}'):
        assign_perm(perm, user, instance)
    return instance
