"""
Base scraper abstract class
"""
from abc import ABC, abstractmethod
from typing import Dict, List, Optional
from datetime import date, datetime
import logging

logger = logging.getLogger(__name__)


class StaleDataError(Exception):
    """Raised when fetched data isn't fresh yet for the target day.

    Distinct from a hard failure: the request succeeded but uma.moe hasn't
    finished rolling out today's update for this circle. The scheduler treats
    this as a signal to re-queue the club later rather than retry immediately
    or surface an error to users.

    ``last_write`` is when uma.moe last touched the circle, if known.
    """

    def __init__(self, message: str = "", last_write: Optional[datetime] = None):
        super().__init__(message)
        self.last_write = last_write


class BaseScraper(ABC):
    """Abstract base class for web scrapers"""
    
    def __init__(self, url: str):
        self.url = url
    
    @abstractmethod
    async def scrape(self) -> Dict[str, List[int]]:
        """
        Scrape the website and return member data
        
        Returns:
            Dict mapping trainer_name -> list of cumulative fan counts per day
            Example: {
                "TrainerName1": [1000000, 2100000, 3050000],  # Day 1, 2, 3
                "TrainerName2": [950000, 2000000, 3200000]
            }
        """
        pass
    
    @abstractmethod
    def get_current_day(self) -> int:
        """Get the current day number (1-indexed)"""
        pass
    
    @abstractmethod
    def get_data_date(self) -> Optional[date]:
        """
        Get the actual date the scraped data belongs to.
        
        Returns:
            date object if data belongs to a different date than today (e.g., Day 1 fallback)
            None if data matches current calendar date
        """
        pass
    
    # NOTE: a `detect_monthly_reset` heuristic used to live here (flagging a reset
    # when any member's fans halved). It was unused, and the equivalent in
    # QuotaCalculator drove an irreversible DELETE off that same fuzzy threshold.
    # Month boundaries are now handled deterministically from the calendar in
    # QuotaCalculator.handle_month_rollover — don't reintroduce a guess.