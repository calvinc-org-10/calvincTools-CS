from typing import (Dict, List, Any, Type, Callable, cast, )
from dataclasses import dataclass
from datetime import datetime, date

from openpyxl import (Workbook, load_workbook )
from openpyxl.styles import PatternFill, Font, fills, colors
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import from_excel, WINDOWS_EPOCH

from ..database import Repository

import logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

ExcelWorkbook_fileext = ".XLSX"
HEADER_FREEZE_PANE_CELL = 'A2'
HEADER_FONT = Font(bold=True)
HEADER_FILL = PatternFill(
    fill_type=fills.FILL_SOLID,
    start_color=colors.Color("00808080"),
    end_color=colors.Color("00808080")
)


#######################################
####### class cExcelFile _IS_ the future!!
#######################################

class SprdsheetFldDescriptor:
    """Descriptor for spreadsheet fields, defining validation rules and cleaning procedures."""
    """Create a field descriptor for spreadsheet field validation.
    
    Args:
        ModelFldName (str): The name of the field in the TargetModel.
        AllowedTypes: tuple (or singleton) specifying allowed types
            for the field value. If not provided, defaults to str.
        CleanProc: Optional cleaning procedure to apply to the field value.
    
    Returns:
        dict: Field descriptor dictionary with ModelFldName and AllowedTypes.
    """
    ModelFldName:str
    RequiredFld:bool
    CalculatedFld:bool
    AllowedTypes:tuple
    ExcelFormat:str | None = None
    CleanProc:Any

    def __init__(self, 
        ModelFldName:str, 
        RequiredFld=None,
        CalculatedFld=None, 
        AllowedTypes=None, 
        ExcelFormat=None, 
        CleanProc=None
        ) -> None:
        self.ModelFldName:str = ModelFldName
        self.RequiredFld:bool = RequiredFld or False
        self.CalculatedFld:bool = CalculatedFld or False
        self.AllowedTypes:tuple = AllowedTypes if AllowedTypes is not None else (str, )
        self.ExcelFormat = ExcelFormat
        self.CleanProc = CleanProc

@dataclass
class svfromws_errorRecord:
    error_level: int | str      # Logging level for the error (e.g., logging.ERROR, logging.WARNING)
    error_type: str             # 'worksheet', 'missing_columns', 'validation', 'type_error'
    error_message: str
    row_number: int | None = None
    incoming_row: dict | None = None
    processed_row: dict | None = None

class cExcelFile(Workbook):
    """Subclass of openpyxl's Workbook to add custom functionality for Excel file handling."""
    
    # this is only used in save_to_listdict. Should these be local to that method instead of class attributes?
    EXCEL_FORMATS = {
        'currency': '$#,##0.00',
        'percentage': '0.00%',
        'date': 'mm/dd/yyyy',
        'datetime': 'mm/dd/yyyy hh:mm:ss',
        'integer': '#,##0',
        'decimal': '#,##0.00'
    }
    _Python_to_Excel_map = {
        int: 'integer',
        float: 'decimal',
        datetime: 'datetime',
        date: 'date',
        bool: None
    }
    
    
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Additional initialization can be added here if needed
    

    @staticmethod
    def _calculate_freeze_address(num_cols: int) -> str:
        """Convert column count to Excel freeze panes cell address.
        
        Args:
            num_cols: Number of columns to freeze (0 = freeze only header row)
            
        Returns:
            Excel cell address for freeze_panes (e.g., 'A2', 'B2', 'D2')
            
        Examples:
            _calculate_freeze_address(0) → 'A2'   # Only header row frozen
            _calculate_freeze_address(1) → 'B2'   # Cols A + header
            _calculate_freeze_address(3) → 'D2'   # Cols A-C + header
        """
        
        if num_cols <= 0:
            return 'A2'  # Default: freeze only header row
        
        freeze_col_letter = get_column_letter(num_cols + 1)
        return f'{freeze_col_letter}2'
    # _calculate_freeze_address

    def _infer_format_from_type(self, value: Any, AllowedTypes: tuple) -> str | None:
        """Infer Excel format from Python type."""
        # Map Python types to format keys
        # int → 'integer'
        # float → 'decimal' 
        # datetime → 'datetime'
        # date → 'date'
        # bool → None (no special format)
        for typ in self._Python_to_Excel_map:
            if isinstance(value, typ) and typ in AllowedTypes:
                return self._Python_to_Excel_map[typ]
        return None
    # _infer_format_from_type

    def _apply_column_format(self, ws, col_index: int, format_key: str) -> None:
        """Apply Excel number format to an entire column."""
        # Get the format string from EXCEL_FORMATS
        # Apply to all data cells (skip header row)
        if format_key not in self.EXCEL_FORMATS:
            logger.warning(f"Unknown format key: {format_key}")
            return
        format_str = self.EXCEL_FORMATS[format_key]
        for row in ws.iter_rows(min_row=2, min_col=col_index, max_col=col_index):
            for cell in row:
                cell.number_format = format_str
    # _apply_column_format

    def auto_adjust_columns(self, ws, max_width: int = 50) -> None:
        """Auto-fit column widths based on content.
        
        Args:
            ws: Worksheet to adjust
            max_width: Maximum column width (prevents extremely wide columns)
        """
        from openpyxl.worksheet.worksheet import Worksheet
        
        if not isinstance(ws, Worksheet):
            logger.warning("auto_adjust_columns: ws is not a valid Worksheet")
            return
        
        for col_index, column in enumerate(ws.columns, start=1):
            max_length = 0
            column_letter = get_column_letter(col_index)
            
            for cell in column:
                try:
                    if cell.value:
                        cell_length = len(str(cell.value))
                        max_length = max(max_length, cell_length)
                except Exception as e:
                    logger.debug(f"Error measuring cell {cell.coordinate}: {e}")
                    pass
            
            # Set width: content length + 2 for padding, capped at max_width
            adjusted_width = min(max_length + 2, max_width)
            ws.column_dimensions[column_letter].width = adjusted_width
            
        logger.debug(f"Auto-adjusted column widths in worksheet '{ws.title}'")
    # auto_adjust_columns

    def load_from_listofdict(self,
        qlist:List[Dict[str, Any]], 
        wsName:str|None = None,
        freezecols:int = 0, 
        auto_adjust: bool = True,
        SprdsheetFlds: Dict[str, SprdsheetFldDescriptor] | None = None,
        auto_format: bool = True,
        ) -> bool:
        """
        Load data from a SQLAlchemy model into the workbook.
        
        Args:
        qset: a QAbstractTableModel or list of dictionaries
        flName: the name of the file to be built (WITHOUT extension!).  It's stored on the server.  If it's to be dl'd, the caller does that
        freezecols = 0: the number of columns to freeze to the left
        auto_adjust: Auto-fit column widths after loading (default: True)

        The top row contains the field names, is always frozen, is bold and is shaded grey

        Returns True if the workbook was successfully populated from the qset, False otherwise.
        """
        
        # create empty worksheet
        wb = self
        baseName = wsName or "Sheet"
        use_parens = not wsName
        candidate = baseName
        n = 0
        while candidate in wb.sheetnames:
            n += 1
            candidate = f"{baseName}({n})" if use_parens else f"{baseName}{n}"
        ws = wb.create_sheet(title=candidate)

        # header row is names of columns
        if qlist:
            fields = list(qlist[0])
            ws.append(fields)

            # append each row
            for row in qlist:
                ws.append(list(row.values())) # type: ignore

            # make header row bold, shade it grey, freeze it
            # ws.show_gridlines = True  #Nope - this is a R/O attribute
            for cell in ws[1]: # type: ignore
                cell.font = HEADER_FONT
                cell.fill = HEADER_FILL
                
            # convert row1 and cols:freezecols to an address (A=0, B=1, C=2 etc) for line below
            freeze_address = self._calculate_freeze_address(freezecols)
            ws.freeze_panes = freeze_address
            logger.debug(f"Set freeze panes to {freeze_address} for {freezecols} columns")

            # Auto-adjust column widths if requested
            if auto_adjust:
                self.auto_adjust_columns(ws)
    
            # Apply formatting if requested
            if auto_format and SprdsheetFlds:
                for col_index, field_name in enumerate(fields, start=1):
                    for spsheet_col, descriptor in SprdsheetFlds.items():
                        if spsheet_col == field_name:
                            format_key = descriptor.ExcelFormat or \
                                        self._infer_format_from_type(qlist[0].get(field_name), 
                                                                    descriptor.AllowedTypes)
                            if format_key:
                                self._apply_column_format(ws, col_index, format_key)
        #endif qlist

        return True
    # load_from_listofdict
    
    ## not needed in CS environment; Qt/PySide6 is not used
    ## come up with a way to handle SQLAlchemy models without relying on Qt/PySide6 ??
    # def load_from_SQLAlchModel(self,
    #     qset:SQLAlchemyTableModel, 
    #     wsName:str|None = None,
    #     freezecols:int = 0, 
    #     auto_adjust: bool = True,
    #     SprdsheetFlds: Dict[str, SprdsheetFldDescriptor] | None = None,
    #     auto_format: bool = True,
    #     ) -> bool:
    #     """
    #     qset: a QAbstractTableModel or list of dictionaries
    #     flName: the name of the file to be built (WITHOUT extension!).  It's stored on the server.  If it's to be dl'd, the caller does that
    #     freezecols = 0: the number of columns to freeze to the left
    #     The top row contains the field names, is always frozen, is bold and is shaded grey

    #     Returns True if the workbook was successfully populated from the qset, False otherwise.
    #     """

    #     # far easier to process a list of dictionaries, so...
    #     if isinstance(qset,QAbstractTableModel):
    #         # make this a util
    #         qlist = qset.getDataAsList()
    #     elif isinstance(qset,list):
    #         qlist = qset
    #     else:
    #         return False
    #     if qlist:
    #         if not isinstance(qlist[0],dict):
    #             # review this later ...
    #             try:
    #                 qlist = [n.__dict__ for n in qlist]
    #             except:
    #                 qlist = []

    #     return self.load_from_listofdict(
    #         qlist, wsName, freezecols, 
    #         auto_adjust=auto_adjust, 
    #         SprdsheetFlds=SprdsheetFlds, 
    #         auto_format=auto_format
    #         )
    # # load_from_SQLAlchModel

    @classmethod
    def load_from_file(cls, filename: str, *args, **kwargs) -> "cExcelFile | None":
        """Load an existing Excel file and return it as cExcelFile.

        Args:
            filename (str): The name of the file to load, including extension.
            For other arguments, see openpyxl.reader.excel.load_workbook() documentation.

        Returns:
            Loaded cExcelFile instance, or None on failure.
        """
        try:
            wb = load_workbook(filename, *args, **kwargs)
            wb.__class__ = cls
            return cast("cExcelFile", wb)
        except Exception as e:
            logger.error(f"Error loading file {filename}: {e}")
            return None
    # load_from_file


    def _build_wksht_model_maps(self, 
            WksheetName: str | None = None, 
            SprdsheetFlds: Dict[str, SprdsheetFldDescriptor] | None = None
            ) -> tuple[Dict, Dict, List[svfromws_errorRecord]]:
        errors = []
        
        """Build worksheet column mappings to model fields."""
        ws = self[WksheetName] if WksheetName in self.sheetnames else self.active
        if ws is None:
            errors.append(
                svfromws_errorRecord(
                    error_level=logging.FATAL,
                    error_type="WorksheetNotFound",
                    error_message=f"Worksheet '{WksheetName}' not found in workbook"),
            )
            return {}, {}, errors

        NOT_MAPPED = ''

        header_values = [cell.value for cell in ws[1] if cell.value]
        modelField_to_spreadsheetColumn_map = {}
        spreadsheetColumn_to_modelField_map = {}
        if SprdsheetFlds is None:
            SprdsheetFlds = {}
        for col_idx, header in enumerate(header_values, start=1):
            # redo - index by column/field name
            # spreadsheetColumn_to_modelField_map: column index -> list of model field names
            # modelField_to_spreadsheetColumn_map: model field name -> list of column indices
            # have value be a list of column indices
            # this way, it's easier to sense if a field or column has multiple mappings or no mappings
            if header:
                excelFieldMapping = SprdsheetFlds.get(str(header), NOT_MAPPED)
                if excelFieldMapping == NOT_MAPPED:
                    continue
                elif isinstance(excelFieldMapping, SprdsheetFldDescriptor):
                    spreadsheetColumn_to_modelField_map.setdefault(col_idx, []).append(excelFieldMapping)
                    modelField_to_spreadsheetColumn_map.setdefault(excelFieldMapping.ModelFldName, []).append(col_idx)
                else:
                    errors.append(
                        svfromws_errorRecord(
                            error_level=logging.ERROR,
                            error_type="InvalidMapping",
                            error_message=f"Invalid mapping for header '{header}'"
                        )
                    )
                # endif excelFieldMapping type check
        return modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors
    # _build_wksht_model_maps

    def validate_worksheet(self,
            WksheetName: str | None = None,
            SprdsheetFlds: Dict[str, SprdsheetFldDescriptor] | None = None,
            required_model_fields: List[str] | None = None
            ) -> tuple[Dict, Dict, List[svfromws_errorRecord]]:
        """Validate worksheet structure before processing.
        
        Args:
            WksheetName: Worksheet name (None = active sheet)
            SprdsheetFlds: Field descriptor dict
            required_model_fields: List of required model field names (mapped via SprdsheetFlds)
            
        Returns:
            return modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors
                - tuple with model <-> spreadsheet column mappings and error list
            
        Checks:
            1. Worksheet exists
            2. Has header row
            3. Expected columns present
            4. Required columns present
            5. No duplicate columns
            6. At least one data row present

        # **Usage:**
        # wb = cExcelFile.load_from_file('import.xlsx')

        # is_valid, errors = wb.validate_worksheet(
        #     WksheetName='Users',
        #     SprdsheetFlds=field_defs,
        #     required_model_fields=['name', 'email']
        # )

        # if not is_valid:
        #     print("Validation failed:")
        #     for error in errors:
        #         print(f"  - {error}")
        # else:
        #     print("Worksheet validation passed! Safe to import.")
        #     # Now proceed with import
        #     data = wb.save_to_listofdict(...)
        """
        errors = []
        wb = self
        
        # Check 1: Worksheet exists - _build_wksht_model_maps necessarily does this
        modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors = self._build_wksht_model_maps(WksheetName, SprdsheetFlds)
        
        ws = wb[WksheetName] if WksheetName in wb.sheetnames else wb.active     # duplicated here because we're asking questions that _build_wksht_model_maps doesn't cover
        if ws is None:
            # errors.append(f"Worksheet '{WksheetName}' not found in workbook") # _build_wksht_model_maps already did this
            return (modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors)
        
        # Check 2: Has header row
        if ws.max_row < 1:
            errors.append(
                svfromws_errorRecord(
                    error_level=logging.ERROR,
                    error_type="NoHeaderRow",
                    error_message="Worksheet is empty (no header row)"
                )
            )
            return (modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors)

        # check columns
        # are there multiple columns mapped to the same model field?
        fld_defnd_twice_list = [model_field for model_field, col_idxs in modelField_to_spreadsheetColumn_map.items()
            if len(col_idxs) > 1]
        if fld_defnd_twice_list:
            errors.append(
                svfromws_errorRecord(
                    error_level=logging.FATAL,
                    error_type="DuplicateMapping",
                    error_message=f"Model fields mapped to multiple spreadsheet columns: {', '.join(sorted(fld_defnd_twice_list))}"
                )
            )
        # are all required model fields mapped to spreadsheet columns?
        if required_model_fields:
            missing_mappings = set(required_model_fields) - set(modelField_to_spreadsheetColumn_map)
            if missing_mappings:
                errors.append(
                    svfromws_errorRecord(
                        error_level=logging.FATAL,
                        error_type="MissingMapping",
                        error_message=f"Required model fields have no spreadsheet column mapping: {', '.join(sorted(missing_mappings))}"
                    )
                )
        if errors:
            return (modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors)
        
        # Check 6: At least one data row
        if ws.max_row < 2:
            errors.append(
                svfromws_errorRecord(
                    error_level=logging.INFO,
                    error_type="NoDataRows",
                    error_message="Worksheet has no data rows (only header)"
                )
            )
        
        return (modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, errors)
    # validate_worksheet
    
    @staticmethod
    def _normalize_cleanproc_result(result: Any) -> tuple[bool, Any, list]:
        """Normalize CleanProc return value to consistent (usefld, cleanval) tuple.
        
        CleanProc can return:
        - tuple[bool, Any]: (use_field, cleaned_value) - preferred format
        - Any other value: treated as cleaned_value, usefld=True if not None
        
        This method normalizes both formats to standard tuple.
        
        Args:
            result: Return value from CleanProc callable
            
        Returns:
            tuple[bool, Any]: (usefld, cleanval) where
                usefld=True means include field in output
                cleanval is the processed value
                
        Examples:
            _normalize_cleanproc_result((True, 'value'))
                → (True, 'value')
            
            _normalize_cleanproc_result((False, None))
                → (False, None)
            
            _normalize_cleanproc_result('value')
                → (True, 'value')
            
            _normalize_cleanproc_result(None)
                → (False, None)
        """
        if isinstance(result, tuple) and len(result) == 3:
            # Already in correct format
            return result
        elif isinstance(result, tuple) and len(result) == 2:
            # Convert 2-tuple to 3-tuple with empty errors list
            return result[0], result[1], []
        # If result is a tuple of unexpected length, treat it as an error and wrap in 3-tuple
        if isinstance(result, tuple):
            return False, None, [f"Unexpected tuple length: {len(result)}"]

        # Convert non-tuple to standard format
        use_field = result is not None
        clean_value = result if use_field else None
        return (use_field, clean_value, [])
    # _normalize_cleanproc_result
    def cleanupfld(self, 
            row,
            val_idx: Any, 
            cleanDesc: SprdsheetFldDescriptor|None,
            modelField_to_spreadsheetColumn_map
        ) -> tuple[bool, Any, list]:
        """Clean and validate a field value according to its allowed types.
        
        Args:
        REDOCUMENT ME!!
            fld: Field name to clean.
            val: Value to clean and validate.
            row: The entire row of data, which may be used in the cleaning procedure.
        
        Returns:
            tuple: (usefld, cleanval) where usefld is True if the field should be used,
                and cleanval is the cleaned value.
        """
        idx0 = val_idx - 1
        val = row[idx0] if 0 < val_idx <= len(row) and row else None
        
        usefld = False
        cleanval = val
        
        if cleanDesc is None:
            # just feed the value back
            usefld = True
            cleanval = val
            return usefld, cleanval, []
        # endif fld not in self.SprdsheetFlds

        errlist = []        
        if callable(cleanDesc.CleanProc):
            result = cleanDesc.CleanProc(val, val_idx, row, modelField_to_spreadsheetColumn_map)
            usefld, cleanval, errlist = self._normalize_cleanproc_result(result)
            if not usefld:
                return usefld, cleanval, errlist
        # if callable(cleanDesc.CleanProc)

        # Validate the cleaned value against the allowed types for this field.
        allowed_types = cleanDesc.AllowedTypes
        if not isinstance(allowed_types, tuple) or allowed_types == ():
            allowed_types = (str, )
        if not cleanDesc.RequiredFld:
            allowed_types += (type(None),)
        usefld = isinstance(cleanval, allowed_types)
        if not usefld:
            errlist.append(svfromws_errorRecord(
                error_level=logging.ERROR,
                error_type="InvalidType",
                error_message=f"Value '{cleanval}' is not of allowed types {allowed_types}.",
                incoming_row=row,
            ))
        
        return usefld, cleanval, errlist
    # cleanupfld

    def save_to_SQLAlchemyModel(self, 
        ssnmaker, 
        TargetModel:Type[Any],
        WksheetName, # default to None?
        SprdsheetFlds:Dict[str,SprdsheetFldDescriptor]|None = None, 
        progress_interval: int = 100,
        progress_callback:Callable[[int, int], None]|None = None,
        validation_callback: Callable[[Dict[str, Any]], List[svfromws_errorRecord]]|None = None,
        batch_size: int = 1000,
        dry_run: bool = False,
        ) -> List[svfromws_errorRecord]:
        """Process the imported spreadsheet data and save it to the database.
        
        Args:
            ssnmaker: Database session for saving the processed data.
            TargetModel: The SQLAlchemy model class to which the data will be saved.
            WksheetName: Name of the worksheet being processed.
            SprdsheetFlds: Mapping of spreadsheet field names to their descriptors.
            required_columns: List of required model field names.
            progress_interval: Interval at which progress updates are reported.
            progress_callback: Callback function for reporting progress.
            validation_callback: Callback function for validating each record.
            batch_size: Number of records to process in each batch.
            dry_run: If True, no changes will be committed to the database.
            
        Returns:
            List of error records (records with $error keys)
        """

        dbdata_list, err_list = self.save_to_listofdict(
            WksheetName, 
            SprdsheetFlds, 
            progress_interval, 
            progress_callback, 
            validation_callback
        )
        # err_list = [d for d in record_data if any(str(k).startswith("$error") for k in d)]
        # dbdata_list = [d for d in record_data if not any(str(k).startswith("$error") for k in d)]
        
        if len(dbdata_list) > 0:
            if dry_run:
                logger.info(f"DRY RUN: Would insert {len(dbdata_list)} records in "
                        f"{(len(dbdata_list) + batch_size - 1) // batch_size} batches")
            else:
                # Insert in batches
                batch_count = 0
                for i in range(0, len(dbdata_list), batch_size):
                    batch = dbdata_list[i:i + batch_size]
                    batch_count += 1
                    
                    try:
                        Repository(ssnmaker, TargetModel).bulk_add_from_listofdict(batch)
                        logger.info(f"Inserted batch {batch_count} ({len(batch)} records)")
                    except Exception as e:
                        logger.error(f"Error inserting batch {batch_count}: {e}", exc_info=True)
                        err = svfromws_errorRecord(
                            error_level=logging.ERROR,
                            error_type='insertion',
                            error_message=f"Error inserting batch {batch_count}: {e}",
                            row_number=batch_count
                        )
                        err_list.append(err)
                        # raise
                    # end try bulk add
                # end for each batch
            # end if dry_run
        # end if there are records to insert
        
        return err_list
    # save_to_SQLAlchemyModel
    

    def save_to_listofdict(self, 
        WksheetName, # default to None?
        SprdsheetFlds:Dict[str,SprdsheetFldDescriptor]|None = None, 
        progress_interval: int = 100,
        progress_callback: Callable[[int, int], None]|None = None,
        validation_callback: Callable[[Dict[str, Any]], List[svfromws_errorRecord]]|None = None,
        ) -> tuple[List[Dict[str, Any]], List[svfromws_errorRecord]]:
      # key will be the SprdsheetName, value is a SprdsheetFldDescriptor
        """Process the imported spreadsheet data and save it to the database.
        
        Args:
            dbsession: Database session for saving the processed data.
            SprsheetName: Name of the spreadsheet being processed.
            data: The data extracted from the spreadsheet to be processed.
            
        """
        wb = self
        err_list:List[svfromws_errorRecord] = []
        data_list = []
                
        if SprdsheetFlds is not None:
            self.SprdsheetFlds = SprdsheetFlds
            required_columns = [fld.ModelFldName for fld in SprdsheetFlds.values() if fld.RequiredFld]
        else:
            required_columns = []
        # endif SprdsheetFlds is not None - calc required_columns
        
        modelField_to_spreadsheetColumn_map, spreadsheetColumn_to_modelField_map, err_list = self.validate_worksheet(
            WksheetName=WksheetName,
            SprdsheetFlds=SprdsheetFlds,
            required_model_fields=required_columns,
            )
        
        shut_it_down = any([
            err.error_level in [logging.CRITICAL, logging.FATAL] for err in err_list
            ])
        if shut_it_down:
            return (data_list, err_list)
        
        ws = wb[WksheetName] if WksheetName in wb.sheetnames else wb.active
        # no need to check existence, since we already validated the worksheet above
        if ws is None:        # but we check anyway, because Pylint might complain otherwise
            return data_list, err_list

        required_column_indices = [
            modelField_to_spreadsheetColumn_map[req_col][0]
            for req_col in required_columns]
        
        # Process each row in the worksheet
        num_rows = ws.max_row
        nRows = 0
        nRowsSkipped = 0
        for row in ws.iter_rows(min_row=2, values_only=True):
            nRows += 1
            
            if nRows % progress_interval == 0:
                print(f"Processing row {nRows} of {num_rows}...")
                if callable(progress_callback):
                    progress_callback(nRows, num_rows)
            # if nRows % progress_interval == 0
            
            sprshtRowErrors = []
            
            # convert row to dict for easier processing, especially for cleanup and validation - keys are model field names, values are cell values
            rowdict =  {modlFldNm: row[colIndx[0]-1] for modlFldNm, colIndx in modelField_to_spreadsheetColumn_map.items()}     # need to subtract 1 because Excel columns are 1-indexed but Python tuples are 0-indexed
            
            # does this row have all required columns? - early test before processing, so just skip row if missing required columns
            if any([row[req_col-1] in (None, '') for req_col in required_column_indices]):
                # should we log which required column is missing?
                # missing_cols = [req_col for req_col in required_column_indices if row[req_col] in (None, '')]
                # if missing_cols:
                #     print(f"Row {nRows} skipped due to missing required columns: {missing_cols}")
                nRowsSkipped += 1
                continue

            record_data = {}
            # process the row
            for idx, fldDescList in spreadsheetColumn_to_modelField_map.items():
                fldDesc = fldDescList[0]
                val = row[idx-1]
                usefld, cleanval, flderrs = self.cleanupfld(row, idx, fldDesc, modelField_to_spreadsheetColumn_map)
                if usefld:
                    dbFldNm = fldDesc.ModelFldName
                    record_data[dbFldNm] = cleanval
                if flderrs:
                    sprshtRowErrors.extend(flderrs)

            # process calculated fields, if any
            # rethink whether calculated fields should be processed differently than regular fields
            #   should they go through cleaning and validation like regular fields?
            if SprdsheetFlds:
                for spshtFldNm, desc in SprdsheetFlds.items():
                    if not desc.CalculatedFld:
                        continue
                    dbFldNm = desc.ModelFldName
                    usefld, cleanval, flderrs = self.cleanupfld(row, 0, desc, modelField_to_spreadsheetColumn_map)
                    if usefld:
                        record_data[dbFldNm] = cleanval
                    if flderrs:
                        sprshtRowErrors.extend(flderrs)
                # end for fld_name, desc in self.SprdsheetFlds.items()
            # endif spreadsheet fields descriptors defined
            
            
            # now, at post-processing, does this row still have all required columns?
            missing_cols = set(required_columns) - set(record_data.keys())
            if missing_cols:
                sprshtRowErrors.append(
                    svfromws_errorRecord(
                        error_level=logging.ERROR,
                        error_type='missing_required_column',
                        error_message=f"Row {nRows} is missing required columns {missing_cols}.",
                        row_number=nRows,
                        incoming_row=rowdict,
                        processed_row=record_data,
                    )
                )

            if not sprshtRowErrors and callable(validation_callback):
                sprshtRowErrors = validation_callback(record_data)

            # create an instance of TargetModel with record_data and add it to the session
            if not sprshtRowErrors:
                data_list.append(record_data)
            else:
                nRowsSkipped += 1
                print(f"Row {nRows} skipped due to validation failure.\n    {record_data}")
                sprshtRowErrors.append(
                    svfromws_errorRecord(
                        error_level=logging.ERROR,
                        error_type='validation',
                        error_message=f"Row {nRows} skipped due to validation failure.",
                        row_number=nRows,
                        incoming_row=rowdict,
                        processed_row=record_data,
                    )
                )
            # endif validRecord

            # combine row errors into the overall error entry
            if sprshtRowErrors:
                rowErr_summary = [svfromws_errorRecord(
                    error_level=max([e.error_level for e in sprshtRowErrors]) if sprshtRowErrors else logging.NOTSET,
                    error_type=','.join([e.error_type for e in sprshtRowErrors]),
                    error_message='\n'.join([e.error_message for e in sprshtRowErrors]),
                    row_number=nRows,
                    incoming_row=rowdict,
                    processed_row=record_data,
                )]
            else:
                rowErr_summary = []
            # endif - build rowErr_summary from sprshtRowErrors; if sprshtRowErrors is empty, rowErr_summary is set to an empty list

            err_list.extend(rowErr_summary)
        # for each row
        
        return data_list, err_list
    # save_to_listofdict

# cExcelFile
    def end_of_class(self):
        """Placeholder method to indicate the end of the cExcelFile class definition."""
        pass


#########################################
# deprecate Excelfile_fromqs
#########################################
def Excelfile_fromqs(qset:List[Dict[str, Any]], flName:str|None = None,
                     freezecols:int = 0, returnFileName: bool = False) -> Workbook|str:
    """
    qset: a QAbstractTableModel or list of dictionaries
    flName: the name of the file to be built (WITHOUT extension!).  It's stored on the server.  If it's to be dl'd, the caller does that
    freezecols = 0: the number of columns to freeze to the left
    The top row contains the field names, is always frozen, is bold and is shaded grey

    used to Return the name of the Workbook file (with extension).  Once I start building in errorchecking and exceptions, other returns may be possible
    Returns the Workbook file (with extension)
    """

    # far easier to process a list of dictionaries, so...
    if isinstance(qset,list):
        qlist = qset
    else:
        return None
    if qlist:
        if not isinstance(qlist[0],dict):
            # review this later ...
            try:
                qlist = [n.__dict__ for n in qlist]
            except:
                qlist = []

    # create empty workbook with an empty worksheet
    wb = Workbook()
    ws = wb.active
    if ws is None:
        ws = wb.create_sheet()

    # header row is names of columns
    if qlist:
        fields = list(qlist[0])
        ws.append(fields)

        # append each row
        for row in qlist:
            ws.append(list(row.values())) # type: ignore

        # make header row bold, shade it grey, freeze it
        # ws.show_gridlines = True  #Nope - this is a R/O attribute
        for cell in ws[1]: # type: ignore
            cell.font = Font(bold=True)
            cell.fill = PatternFill(fill_type=fills.FILL_SOLID,
                            start_color=colors.Color("00808080"),
                            end_color=colors.Color("00808080")
                            )
        #TODO: convert row1 and cols:freezecols to an address (A=0, B=1, C=2 etc) for line below
        ws.freeze_panes ='A2'
        #TODO: if freezecols passed, freeze them, too


    # save the workbook
    if flName:
        wb.save(flName+ExcelWorkbook_fileext)
    
    if returnFileName:
        # close the workbook
        wb.close()
        # and return file Name to the caller
        return (flName+ExcelWorkbook_fileext if flName else "")
    else:
        # return the workbook itself
        return wb
    #endif returnFileName


class UpldSprdsheet():
    """Base class for handling spreadsheet uploads with field validation.
    
    This class provides functionality for processing uploaded spreadsheets,
    validating field types, and cleaning data according to defined rules.
    
    Attributes:
        TargetModel: The target ORM model class for the spreadsheet data.
        SprdsheetDateEpoch: Date epoch used for spreadsheet date conversion.
        SprdsheetFlds (dict): Dictionary mapping spreadsheet field names to field descriptors.
    """
    TargetModel = None
    SprdsheetDateEpoch = WINDOWS_EPOCH

    def SprdsheetFldDescriptor_creator(self, ModelFldName, AllowedTypes):
        """Create a field descriptor for spreadsheet field validation.
        
        Args:
            ModelFldName (str): The name of the field in the TargetModel.
            AllowedTypes: List of tuples (type, cleanproc) specifying allowed types
                and their cleaning procedures. Empty list if any string is allowed.
        
        Returns:
            dict: Field descriptor dictionary with ModelFldName and AllowedTypes.
        """
        return  {
            # 'SprdsheetName': None,    # nope, this will be the index of SprdsheetFlds
            'ModelFldName': ModelFldName,
            'AllowedTypes': AllowedTypes,     
        }
    
    SprdsheetFlds = {}  # key will be the SprdsheetName, value is a SprdsheetFldDescriptor

    def cleanupfld(self, fld, val):
        """Clean and validate a field value according to its allowed types.
        
        Args:
            fld: Field name to clean.
            val: Value to clean and validate.
        
        Returns:
            tuple: (usefld, cleanval) where usefld is True if the field should be used,
                and cleanval is the cleaned value.
        """
        usefld = False
        cleanval = None
        
        if fld not in self.SprdsheetFlds:
            # just feed the value back
            usefld = True
            cleanval = val
        elif not self.SprdsheetFlds[fld]['AllowedTypes']:
            usefld = (val is not None)
            if usefld: cleanval = str(val)
        else:
            for type, cleanproc in self.SprdsheetFlds[fld]['AllowedTypes']:
                if isinstance(val, type):
                    usefld = True
                    cleanval = cleanproc(val)
                    break
                #endif instance(val, type)
            #endfor type, cleanproc
        #endif fld not in self.SprdsheetFlds

    def process_spreadsheet(self, SprsheetName):
        """Process a spreadsheet file.
        
        Args:
            SprsheetName: Name or path of the spreadsheet to process.
        
        Note:
            This method is not yet implemented.
        """
        pass

